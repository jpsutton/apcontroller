# Built by the OpenWrt SDK (see ../Makefile) or natively for tests.
CFLAGS ?= -O2
CFLAGS += -std=gnu11 -Wall -Wextra -Werror
OBJS = main.o dhcp.o table.o

apctl-dhcpsnoop: $(OBJS)
	$(CC) $(LDFLAGS) -o $@ $(OBJS)

%.o: %.c dhcp.h table.h
	$(CC) $(CPPFLAGS) $(CFLAGS) -c -o $@ $<

clean:
	rm -f apctl-dhcpsnoop *.o

.PHONY: clean
