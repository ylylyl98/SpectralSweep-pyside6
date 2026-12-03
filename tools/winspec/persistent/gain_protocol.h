#ifndef WS_PERSISTENT_GAIN_PROTOCOL_H
#define WS_PERSISTENT_GAIN_PROTOCOL_H

/* Private operations on the already-bound Trenton port. */
#define WS_PIPP_GAIN_ARM  17
#define WS_PIPP_GAIN_READ 18

static DWORD ws_gain_word(DWORD gain) {
    return gain == 1 ? 0x08UL : gain == 3 ? 0x88UL : 0;
}
#endif
