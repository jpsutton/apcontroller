# Native unit tests (with AddressSanitizer/UBSan): make -C test
CC ?= cc
CFLAGS = -std=gnu11 -Wall -Wextra -Werror -g -fsanitize=address,undefined -fno-omit-frame-pointer

test_dhcp: test_dhcp.c ../src/dhcp.c ../src/table.c ../src/dhcp.h ../src/table.h
	$(CC) $(CFLAGS) -o $@ test_dhcp.c ../src/dhcp.c ../src/table.c

check: test_dhcp
	./test_dhcp

clean:
	rm -f test_dhcp

.PHONY: check clean
