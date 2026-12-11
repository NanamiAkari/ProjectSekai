// PJSK Native Multi-Touch Bridge for PlayTools.framework (Mac Catalyst)
// Provides a clean 10-finger continuous UITouch/UIEvent pool over 127.0.0.1:27182 UDP,
// fixing PTFakeMetaTouch's livingTouchAry leak and PlayTools' single-mouse / +40ms joystick limits.

#import <UIKit/UIKit.h>
#import <Foundation/Foundation.h>
#import <CoreGraphics/CoreGraphics.h>
#import <os/lock.h>
#import <pthread.h>
#import <arpa/inet.h>
#import <netinet/in.h>
#import <sys/socket.h>
#import <unistd.h>
#import <string.h>
#import <stdio.h>
#import <time.h>

#define PJSK_BRIDGE_PORT 27182
#define PJSK_MAGIC 0x544D4A50u /* "PJMT" little-endian */
#define PJSK_MAX_FINGERS 10
#define PJSK_MAX_OPS_PER_BATCH 16
#define PJSK_QUEUE_CAP 512

enum {
    PJSK_CMD_PING  = 0,
    PJSK_CMD_BATCH = 1,
    PJSK_CMD_CLEAR = 2,
};

typedef struct __attribute__((packed)) {
    uint32_t magic;
    uint8_t  cmd;
    uint8_t  count;
    uint16_t seq;
} PJSKPacketHeader;

typedef struct __attribute__((packed)) {
    uint8_t  finger_id;
    uint8_t  phase;   /* UITouchPhase: 0=Began, 1=Moved, 2=Stationary, 3=Ended, 4=Cancelled */
    uint16_t flags;
    float    norm_x;
    float    norm_y;
} PJSKTouchOp;

typedef struct {
    uint8_t     cmd;
    uint8_t     count;
    uint16_t    seq;
    PJSKTouchOp ops[PJSK_MAX_OPS_PER_BATCH];
} PJSKBatch;

/* Private UIKit + PlayTools KIFAdditions selectors already present at runtime */
@interface UITouch (PJSKBridgePrivate)
- (id)initAtPoint:(CGPoint)point inWindow:(UIWindow *)window onView:(UIView *)view;
- (void)setLocationInWindow:(CGPoint)location;
- (void)setPhaseAndUpdateTimestamp:(UITouchPhase)phase;
- (void)_setLocationInWindow:(CGPoint)location resetPrevious:(BOOL)resetPrevious;
- (void)setWindow:(UIWindow *)window;
- (void)setView:(UIView *)view;
- (void)setPhase:(UITouchPhase)phase;
- (void)setTimestamp:(NSTimeInterval)timestamp;
- (void)setIsTap:(BOOL)isTap;
- (void)_setIsFirstTouchForView:(BOOL)firstTouchForView;
- (void)kif_setHidEvent;
@end

@interface UIApplication (PJSKBridgePrivate)
- (UIEvent *)_touchesEvent;
@end

@interface UIEvent (PJSKBridgePrivate)
- (void)_clearTouches;
- (void)_addTouch:(UITouch *)touch forDelayedDelivery:(BOOL)delayed;
@end

static os_unfair_lock g_queue_lock = OS_UNFAIR_LOCK_INIT;
static PJSKBatch g_queue[PJSK_QUEUE_CAP];
static uint32_t g_q_head = 0;
static uint32_t g_q_tail = 0;

static CFRunLoopSourceRef g_rl_source = NULL;
static UITouch *g_touches[PJSK_MAX_FINGERS] = { nil };
static uint64_t g_last_began_ns[PJSK_MAX_FINGERS] = { 0 };
static uint64_t g_batches_processed = 0;
static uint64_t g_ops_processed = 0;
static CGFloat g_last_win_w = 0.0;
static CGFloat g_last_win_h = 0.0;
static int g_active_count = 0;

static UIWindow *pjsk_find_key_window(void) {
    UIApplication *app = [UIApplication sharedApplication];
    if (!app) return nil;
    UIWindow *fallback = nil;
    for (UIScene *scene in app.connectedScenes) {
        if (![scene isKindOfClass:[UIWindowScene class]]) continue;
        UIWindowScene *ws = (UIWindowScene *)scene;
        for (UIWindow *w in ws.windows) {
            if (w.hidden || w.bounds.size.width < 100.0 || w.bounds.size.height < 100.0) continue;
            if (w.isKeyWindow) return w;
            if (!fallback) fallback = w;
        }
    }
    if (fallback) return fallback;
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
    if (app.keyWindow && app.keyWindow.bounds.size.width >= 100.0) return app.keyWindow;
    for (UIWindow *w in app.windows) {
        if (!w.hidden && w.bounds.size.width >= 100.0) return w;
    }
#pragma clang diagnostic pop
    return nil;
}

static UITouch *pjsk_create_touch(CGPoint pt, UIWindow *win, UIView *view) {
    UITouch *t = [UITouch alloc];
    if ([t respondsToSelector:@selector(initAtPoint:inWindow:onView:)]) {
        t = [t initAtPoint:pt inWindow:win onView:view];
        return t;
    }
    /* Fallback if KIFAdditions is ever unavailable */
    t = [t init];
    if (!t) return nil;
    if ([t respondsToSelector:@selector(setWindow:)]) [t setWindow:win];
    if ([t respondsToSelector:@selector(_setLocationInWindow:resetPrevious:)]) {
        [t _setLocationInWindow:pt resetPrevious:YES];
    }
    if ([t respondsToSelector:@selector(setView:)]) [t setView:view];
    if ([t respondsToSelector:@selector(setPhase:)]) [t setPhase:UITouchPhaseBegan];
    if ([t respondsToSelector:@selector(_setIsFirstTouchForView:)]) [t _setIsFirstTouchForView:YES];
    if ([t respondsToSelector:@selector(setIsTap:)]) [t setIsTap:NO];
    if ([t respondsToSelector:@selector(setTimestamp:)]) {
        [t setTimestamp:[[NSProcessInfo processInfo] systemUptime]];
    }
    if ([t respondsToSelector:@selector(kif_setHidEvent)]) [t kif_setHidEvent];
    return t;
}

static void pjsk_update_touch(UITouch *t, CGPoint pt, UITouchPhase phase) {
    if (!t) return;
    if ([t respondsToSelector:@selector(setLocationInWindow:)]) {
        [t setLocationInWindow:pt];
    } else if ([t respondsToSelector:@selector(_setLocationInWindow:resetPrevious:)]) {
        [t _setLocationInWindow:pt resetPrevious:NO];
    }
    if ([t respondsToSelector:@selector(setPhaseAndUpdateTimestamp:)]) {
        [t setPhaseAndUpdateTimestamp:phase];
    } else {
        if ([t respondsToSelector:@selector(setTimestamp:)]) {
            [t setTimestamp:[[NSProcessInfo processInfo] systemUptime]];
        }
        if ([t respondsToSelector:@selector(setPhase:)]) {
            [t setPhase:phase];
        }
        if ([t respondsToSelector:@selector(kif_setHidEvent)]) {
            [t kif_setHidEvent];
        }
    }
}

static void pjsk_send_current_touches(void) {
    UIApplication *app = [UIApplication sharedApplication];
    if (!app || ![app respondsToSelector:@selector(_touchesEvent)]) return;
    UIEvent *event = [app _touchesEvent];
    if (!event) return;
    [event _clearTouches];

    int count_added = 0;
    for (int i = 0; i < PJSK_MAX_FINGERS; i++) {
        UITouch *t = g_touches[i];
        if (t != nil) {
            [event _addTouch:t forDelayedDelivery:NO];
            count_added++;
        }
    }
    if (count_added > 0) {
        [app sendEvent:event];
    }

    int live = 0;
    for (int i = 0; i < PJSK_MAX_FINGERS; i++) {
        UITouch *t = g_touches[i];
        if (t == nil) continue;
        UITouchPhase ph = t.phase;
        if (ph == UITouchPhaseEnded || ph == UITouchPhaseCancelled) {
            g_touches[i] = nil;
        } else {
            if (ph == UITouchPhaseBegan || ph == UITouchPhaseMoved) {
                if ([t respondsToSelector:@selector(setPhase:)]) {
                    [t setPhase:UITouchPhaseStationary];
                }
            }
            live++;
        }
    }
    g_active_count = live;
}

static void pjsk_execute_batch(const PJSKBatch *batch) {
    UIWindow *win = pjsk_find_key_window();
    if (!win) return;
    CGSize sz = win.bounds.size;
    g_last_win_w = sz.width;
    g_last_win_h = sz.height;

    if (batch->cmd == PJSK_CMD_CLEAR) {
        BOOL any = NO;
        memset(g_last_began_ns, 0, sizeof(g_last_began_ns));
        for (int i = 0; i < PJSK_MAX_FINGERS; i++) {
            UITouch *t = g_touches[i];
            if (t != nil) {
                CGPoint cur = [t locationInView:win];
                pjsk_update_touch(t, cur, UITouchPhaseCancelled);
                any = YES;
            }
        }
        if (any) {
            pjsk_send_current_touches();
        }
        return;
    }

    if (batch->cmd != PJSK_CMD_BATCH || batch->count == 0) return;

    /* First check if any incoming BEGAN collides with an already-active slot;
       if so, end the stale touch in a separate flush before beginning the new one. */
    BOOL needs_pre_flush = NO;
    for (int i = 0; i < batch->count; i++) {
        const PJSKTouchOp *op = &batch->ops[i];
        if (op->finger_id >= PJSK_MAX_FINGERS) continue;
        if (op->phase == UITouchPhaseBegan && g_touches[op->finger_id] != nil) {
            UITouch *old = g_touches[op->finger_id];
            pjsk_update_touch(old, [old locationInView:win], UITouchPhaseEnded);
            g_last_began_ns[op->finger_id] = 0;
            needs_pre_flush = YES;
        }
    }
    if (needs_pre_flush) {
        pjsk_send_current_touches();
    }

    /* Apply all operations in this atomic frame batch */
    const uint64_t kMinBeganToEndNs = 14000000ULL; /* 14ms: prevent Unity same-frame BEGAN+ENDED tap swallow */
    uint64_t now_ns = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    BOOL modified = NO;
    for (int i = 0; i < batch->count; i++) {
        const PJSKTouchOp *op = &batch->ops[i];
        if (op->finger_id >= PJSK_MAX_FINGERS) continue;

        CGPoint pt = CGPointMake((CGFloat)op->norm_x * sz.width, (CGFloat)op->norm_y * sz.height);
        UITouchPhase ph = (UITouchPhase)op->phase;
        UITouch *existing = g_touches[op->finger_id];

        if (ph == UITouchPhaseBegan) {
            UIView *hit = [win hitTest:pt withEvent:nil];
            if (!hit) hit = win;
            UITouch *t = pjsk_create_touch(pt, win, hit);
            if (t) {
                g_touches[op->finger_id] = t;
                g_last_began_ns[op->finger_id] = now_ns;
                modified = YES;
            }
        } else if (ph == UITouchPhaseMoved) {
            if (existing != nil) {
                pjsk_update_touch(existing, pt, UITouchPhaseMoved);
                modified = YES;
            } else {
                /* Gracefully recover if BEGAN packet was dropped */
                UIView *hit = [win hitTest:pt withEvent:nil];
                if (!hit) hit = win;
                UITouch *t = pjsk_create_touch(pt, win, hit);
                if (t) {
                    g_touches[op->finger_id] = t;
                    g_last_began_ns[op->finger_id] = now_ns;
                    modified = YES;
                }
            }
        } else if (ph == UITouchPhaseEnded || ph == UITouchPhaseCancelled) {
            if (existing != nil) {
                uint64_t began_ns = g_last_began_ns[op->finger_id];
                uint64_t elapsed = (began_ns != 0 && now_ns > began_ns) ? (now_ns - began_ns) : kMinBeganToEndNs;
                if (ph == UITouchPhaseEnded && began_ns != 0 && elapsed < kMinBeganToEndNs) {
                    /* Defer ONLY this finger's ENDED without blocking g_queue or any other finger! */
                    uint8_t target_fid = op->finger_id;
                    UITouch *target_touch = existing;
                    CGPoint target_pt = pt;
                    int64_t delay_ns = (int64_t)(kMinBeganToEndNs - elapsed + 2000000ULL);
                    dispatch_after(
                        dispatch_time(DISPATCH_TIME_NOW, delay_ns),
                        dispatch_get_main_queue(),
                        ^{
                            if (g_touches[target_fid] == target_touch) {
                                pjsk_update_touch(target_touch, target_pt, UITouchPhaseEnded);
                                g_last_began_ns[target_fid] = 0;
                                pjsk_send_current_touches();
                            }
                        }
                    );
                } else {
                    pjsk_update_touch(existing, pt, ph);
                    g_last_began_ns[op->finger_id] = 0;
                    modified = YES;
                }
            }
        } else if (ph == UITouchPhaseStationary) {
            if (existing != nil) {
                pjsk_update_touch(existing, pt, UITouchPhaseStationary);
                modified = YES;
            }
        }
        g_ops_processed++;
    }

    if (modified) {
        pjsk_send_current_touches();
    }
    g_batches_processed++;
}

static void pjsk_rl_perform(void *info) {
    (void)info;
    @autoreleasepool {
        /* Drain queued batches in strict FIFO order with zero head-of-line blocking */
        for (;;) {
            PJSKBatch batch;
            BOOL has_item = NO;
            os_unfair_lock_lock(&g_queue_lock);
            if (g_q_head != g_q_tail) {
                batch = g_queue[g_q_head % PJSK_QUEUE_CAP];
                g_q_head++;
                has_item = YES;
            }
            os_unfair_lock_unlock(&g_queue_lock);
            if (!has_item) break;
            pjsk_execute_batch(&batch);
        }
    }
}

static void *pjsk_udp_thread(void *arg) {
    (void)arg;
    pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);

    int fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (fd < 0) return NULL;

    int yes = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
    int rcvbuf = 262144;
    setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &rcvbuf, sizeof(rcvbuf));

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(PJSK_BRIDGE_PORT);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);

    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        close(fd);
        return NULL;
    }

    uint8_t buf[512];
    for (;;) {
        struct sockaddr_in peer;
        socklen_t peer_len = sizeof(peer);
        ssize_t n = recvfrom(fd, buf, sizeof(buf), 0, (struct sockaddr *)&peer, &peer_len);
        if (n < (ssize_t)sizeof(PJSKPacketHeader)) continue;

        PJSKPacketHeader hdr;
        memcpy(&hdr, buf, sizeof(hdr));
        if (hdr.magic != PJSK_MAGIC) continue;

        if (hdr.cmd == PJSK_CMD_PING) {
            /* Refresh window size asynchronously if not yet cached */
            if (g_last_win_w <= 0.0) {
                dispatch_async(dispatch_get_main_queue(), ^{
                    UIWindow *w = pjsk_find_key_window();
                    if (w) {
                        g_last_win_w = w.bounds.size.width;
                        g_last_win_h = w.bounds.size.height;
                    }
                });
            }
            char resp[160];
            int rlen = snprintf(
                resp, sizeof(resp),
                "PJSK_BRIDGE_OK %.1f %.1f %d %llu %llu",
                (double)g_last_win_w, (double)g_last_win_h,
                g_active_count,
                (unsigned long long)g_batches_processed,
                (unsigned long long)g_ops_processed
            );
            sendto(fd, resp, (size_t)rlen, 0, (struct sockaddr *)&peer, peer_len);
            continue;
        }

        if (hdr.cmd == PJSK_CMD_BATCH || hdr.cmd == PJSK_CMD_CLEAR) {
            uint8_t cnt = hdr.count;
            if (cnt > PJSK_MAX_OPS_PER_BATCH) cnt = PJSK_MAX_OPS_PER_BATCH;
            size_t needed = sizeof(PJSKPacketHeader) + (size_t)cnt * sizeof(PJSKTouchOp);
            if (hdr.cmd == PJSK_CMD_BATCH && (size_t)n < needed) continue;

            PJSKBatch batch;
            memset(&batch, 0, sizeof(batch));
            batch.cmd = hdr.cmd;
            batch.count = cnt;
            batch.seq = hdr.seq;
            if (cnt > 0) {
                memcpy(batch.ops, buf + sizeof(PJSKPacketHeader), (size_t)cnt * sizeof(PJSKTouchOp));
            }

            os_unfair_lock_lock(&g_queue_lock);
            if ((g_q_tail - g_q_head) < PJSK_QUEUE_CAP) {
                g_queue[g_q_tail % PJSK_QUEUE_CAP] = batch;
                g_q_tail++;
            }
            os_unfair_lock_unlock(&g_queue_lock);

            if (g_rl_source != NULL) {
                CFRunLoopSourceSignal(g_rl_source);
                CFRunLoopWakeUp(CFRunLoopGetMain());
            }
        }
    }
    return NULL;
}

__attribute__((constructor))
static void pjsk_touch_bridge_init(void) {
    @autoreleasepool {
        NSString *bid = [[NSBundle mainBundle] bundleIdentifier];
        /* Activate inside Project Sekai (or any PlayCover game if explicitly requested) */
        if (bid && ![bid isEqualToString:@"com.sega.pjsekai"] && ![bid hasPrefix:@"com.sega.pjsekai"]) {
            return;
        }

        CFRunLoopSourceContext ctx;
        memset(&ctx, 0, sizeof(ctx));
        ctx.version = 0;
        ctx.perform = pjsk_rl_perform;
        g_rl_source = CFRunLoopSourceCreate(kCFAllocatorDefault, -1, &ctx);
        if (g_rl_source) {
            CFRunLoopAddSource(CFRunLoopGetMain(), g_rl_source, kCFRunLoopCommonModes);
        }

        pthread_t th;
        pthread_create(&th, NULL, pjsk_udp_thread, NULL);
        pthread_detach(th);
    }
}
