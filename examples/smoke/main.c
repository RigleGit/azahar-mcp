#include <3ds.h>
#include <stdio.h>

#define AZAHAR_MCP_MAILBOX_IMPLEMENTATION
#include "azahar_mcp_mailbox.h"

volatile u32 smoke_a_presses = 0;
struct SmokeState {
    u32 presses;
};
volatile struct SmokeState smoke_state;

int main(void) {
    gfxInitDefault();
    consoleInit(GFX_TOP, NULL);
    FILE *log = fopen("sdmc:/smoke.log", "w");
    if (log == NULL) {
        gfxExit();
        return 1;
    }

    puts("Azahar MCP smoke probe");
    fputs("SMOKE_READY\n", log);
    fflush(log);
    while (aptMainLoop()) {
        hidScanInput();
        u32 down = hidKeysDown();
        u32 held = hidKeysHeld();
        azahar_mcp_mailbox_apply(&down, &held, NULL);
        if (down & KEY_A) {
            smoke_a_presses++;
            smoke_state.presses++;
            puts("A received");
            fputs("SMOKE_A_RECEIVED\n", log);
            fflush(log);
        }
        gspWaitForVBlank();
    }

    fclose(log);
    gfxExit();
    return 0;
}
