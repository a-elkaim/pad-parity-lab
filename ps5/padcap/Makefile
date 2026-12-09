# Build: inside WSL, `bash build.sh` (it makes hookblob.h first, then this).
ifdef PS5_PAYLOAD_SDK
    include $(PS5_PAYLOAD_SDK)/toolchain/prospero.mk
else
    $(error PS5_PAYLOAD_SDK is undefined)
endif

ELF := padcap.elf
CFLAGS := -Wall -Werror -O2 -g

all: $(ELF)

$(ELF): main.c hookblob.h padcap.h
	$(CC) $(CFLAGS) -o $@ main.c

clean:
	rm -f $(ELF)
