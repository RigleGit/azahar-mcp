include $(DEVKITARM)/3ds_rules

ARCH := -march=armv6k -mtune=mpcore -mfloat-abi=hard -mtp=soft
CFLAGS += $(ARCH) -g -O2 -Wall -mword-relocations -D__3DS__
CPPFLAGS += -I../../include -I$(CTRULIB)/include
LDFLAGS += $(ARCH) -specs=3dsx.specs -L$(CTRULIB)/lib
LDLIBS += -lctru -lm

.PHONY: all clean

all: smoke.3dsx

smoke.elf: main.c ../../include/azahar_mcp_mailbox.h
	$(CC) $(CPPFLAGS) $(CFLAGS) $(LDFLAGS) -o $@ $< $(LDLIBS)

smoke.3dsx: smoke.elf
	$(DEVKITPRO)/tools/bin/3dsxtool $< $@

clean:
	rm -f smoke.elf smoke.3dsx
