#ifndef WS_PERSISTENT_LONG_EXPOSURE_H
#define WS_PERSISTENT_LONG_EXPOSURE_H

#ifndef WS_LONG_EXPOSURE_PROTOCOL
#define WS_LONG_EXPOSURE_PROTOCOL 0
#endif

#define WS_EXPOSURE_MIN_MS 10UL
#define WS_SHORT_EXPOSURE_MAX_MS 1000UL
#if WS_LONG_EXPOSURE_PROTOCOL == 1 || WS_LONG_EXPOSURE_PROTOCOL == 2
#define WS_EXPOSURE_MAX_MS 5000UL
#define WS_PUBLICATION_OVERHEAD_MS 10000UL
/* Accommodate controller timing granularity, while rejecting a premature
 * frame from an older recipe. Both timestamps use QueryPerformanceCounter. */
#define WS_PUBLICATION_EARLY_TOLERANCE_MS 20.0
#elif WS_LONG_EXPOSURE_PROTOCOL == 0
#define WS_EXPOSURE_MAX_MS WS_SHORT_EXPOSURE_MAX_MS
#else
#error Unsupported persistent long exposure protocol
#endif

#if WS_LONG_EXPOSURE_PROTOCOL == 2
#define WS_EXPOSURE_MIN_US 20UL
#define WS_EXPOSURE_MAX_US 0xffffffffUL
#define WS_PIPP_EXPOSURE_ARM 15
#define WS_PIPP_EXPOSURE_READ 16

/* Legacy ST-133 writes a mantissa byte to 0x32 and an exponent to 0x34.
 * The high bit of the final 0x34 selects 100 ns ticks instead of 1 ms.
 * Reading selector 0x32 would START acquisition. The binding only records
 * acknowledged output writes and publishes the resulting timer encoding. */
typedef struct ws_exposure_timer {
 unsigned long mantissa, selector;
} ws_exposure_timer;

static unsigned long long ws_timer_quantum_100ns(const ws_exposure_timer*t){
 if(!t->mantissa||t->mantissa>255||t->selector&~0x8fUL)return 0;
 return (t->selector&0x80?1ULL:10000ULL)<<(t->selector&15);
}
#endif

#endif
