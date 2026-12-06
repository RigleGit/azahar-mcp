/*
    azahar_mcp_mailbox.h - optional live-input mailbox for azahar-mcp.

    Single-header, C99/C++11, libctru. Copyright (c) 2026 Rodrigo Iglesias. MIT.

    Lets azahar-mcp inject buttons and touch into a running
    homebrew through Azahar's RPC WriteMemory, without window focus or OS
    permissions. Compile it only into debug builds.

    Usage (one translation unit):
        #define AZAHAR_MCP_MAILBOX_IMPLEMENTATION
        #include "azahar_mcp_mailbox.h"

    Each frame, after hidScanInput():
        u32 down = hidKeysDown(), held = hidKeysHeld();
        touchPosition touch; hidTouchRead(&touch);
        azahar_mcp_mailbox_apply(&down, &held, &touch);

    Host protocol (all fields little endian u32 unless noted):
        1. host writes keys/frames/touch fields
        2. host writes `seq` (any new value) last
        3. app latches the command on its next frame and sets ack = seq
        The injected keys are OR-ed into held for `frames` frames; `down`
        gets the rising edge. The app increments `frame` every frame.
*/

#ifndef AZAHAR_MCP_MAILBOX_H
#define AZAHAR_MCP_MAILBOX_H

#include <3ds.h>

#ifdef __cplusplus
extern "C" {
#endif

#define AZAHAR_MCP_MAILBOX_MAGIC 0x50434D41u /* "AMCP" */
#define AZAHAR_MCP_MAILBOX_VERSION 1u
#define AZAHAR_MCP_TOUCH_ACTIVE 0x1u

typedef struct AzaharMcpMailbox {
  volatile u32 magic;     /* 0x00 set by the app on first apply */
  volatile u32 version;   /* 0x04 */
  volatile u32 seq;       /* 0x08 host command sequence (written last) */
  volatile u32 ack;       /* 0x0C last seq consumed by the app */
  volatile u32 keys;      /* 0x10 libctru KEY_* mask to hold */
  volatile u32 frames;    /* 0x14 frames to hold the command */
  volatile u32 flags;     /* 0x18 AZAHAR_MCP_TOUCH_ACTIVE */
  volatile u16 touch_x;   /* 0x1C 0..319 */
  volatile u16 touch_y;   /* 0x1E 0..239 */
  volatile u32 frame;     /* 0x20 app heartbeat, +1 per apply */
  volatile u32 active;    /* 0x24 frames left of the current command */
  volatile u32 user[6];   /* 0x28 free for app state export (mode, page...) */
} AzaharMcpMailbox;

extern AzaharMcpMailbox g_azahar_mcp_input;

void azahar_mcp_mailbox_apply(u32 *keys_down, u32 *keys_held, touchPosition *touch);

#ifdef __cplusplus
}
#endif

#ifdef AZAHAR_MCP_MAILBOX_IMPLEMENTATION

#ifdef __cplusplus
extern "C" {
#endif

AzaharMcpMailbox g_azahar_mcp_input __attribute__((used)) = {
    AZAHAR_MCP_MAILBOX_MAGIC, AZAHAR_MCP_MAILBOX_VERSION, 0, 0, 0, 0, 0, 0, 0, 0, 0,
    {0, 0, 0, 0, 0, 0}};

void azahar_mcp_mailbox_apply(u32 *keys_down, u32 *keys_held, touchPosition *touch) {
  static u32 prev_injected = 0;
  static u32 cur_keys = 0, cur_flags = 0;
  static u16 cur_x = 0, cur_y = 0;
  AzaharMcpMailbox *mb = &g_azahar_mcp_input;
  mb->frame++;
  if (mb->seq != mb->ack) {
    cur_keys = mb->keys;
    cur_flags = mb->flags;
    cur_x = mb->touch_x;
    cur_y = mb->touch_y;
    mb->active = mb->frames ? mb->frames : 1;
    mb->ack = mb->seq;
  }
  u32 injected = 0;
  if (mb->active) {
    injected = cur_keys;
    if (cur_flags & AZAHAR_MCP_TOUCH_ACTIVE) {
      injected |= KEY_TOUCH;
      if (touch) {
        touch->px = cur_x;
        touch->py = cur_y;
      }
    }
    mb->active--;
  }
  if (keys_held)
    *keys_held |= injected;
  if (keys_down)
    *keys_down |= injected & ~prev_injected;
  prev_injected = injected;
}

#ifdef __cplusplus
}
#endif

#endif /* AZAHAR_MCP_MAILBOX_IMPLEMENTATION */
#endif /* AZAHAR_MCP_MAILBOX_H */
