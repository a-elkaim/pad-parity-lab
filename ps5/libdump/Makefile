# Build: inside WSL, `bash build.sh` (sets PS5_PAYLOAD_SDK and the LLVM 18 path).
ifdef PS5_PAYLOAD_SDK
    include $(PS5_PAYLOAD_SDK)/toolchain/prospero.mk
else
    $(error PS5_PAYLOAD_SDK is undefined)
endif

ELF := libdump.elf
CFLAGS := -Wall -Werror -O2 -g

all: $(ELF)

$(ELF): main.c
	$(CC) $(CFLAGS) -o $@ $^

clean:
	rm -f $(ELF)
