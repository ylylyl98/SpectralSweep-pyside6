#ifndef WS_PERSISTENT_TEMPERATURE_PROTOCOL_H
#define WS_PERSISTENT_TEMPERATURE_PROTOCOL_H

#if WS_TEMPERATURE_PROTOCOL
#if WS_TEMPERATURE_PROTOCOL != 1
#error Unsupported persistent temperature protocol
#endif
#include "temperature_read.h"

/* Private operation on the existing WsPippFrameV1 dispatch. Both ends are
 * built together for the same 32-bit, hash-pinned ST133 session runtime. */
#define WS_PIPP_TEMPERATURE 14

enum ws_persistent_temperature_state {
 WS_TEMPERATURE_LOCKED=1, WS_TEMPERATURE_UNLOCKED, WS_TEMPERATURE_RANGE_ENDPOINT
};

typedef struct ws_persistent_temperature {
 DWORD state;
 double celsius;
 ws_temperature_detail detail;
} ws_persistent_temperature;

#if WS_SETPOINT_PROTOCOL
#if WS_SETPOINT_PROTOCOL != 1
#error Unsupported persistent setpoint protocol
#endif
/* The original ST133 setter (contrman RVA CA23E -> 6F3A) programs the cooling
 * target with one register-0x46 output of round((base-T)/resolution). For the
 * pinned type-10 image (base -25 C, 0.5 C/count) the EEPROM factory target
 * -100 C is count 150. No other count is admitted. */
#define WS_PIPP_SETPOINT 19
#define WS_SETPOINT_COUNT 150
#define WS_SETPOINT_CELSIUS (-100.0)
#endif
#endif
#endif
