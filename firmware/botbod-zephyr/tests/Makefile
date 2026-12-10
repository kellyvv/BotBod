CC ?= cc
CFLAGS := -std=c99 -Wall -Wextra -Werror -Werror=incompatible-pointer-types -fsanitize=address,undefined
INCLUDES := -I../include
SRCS := ../src/botbod_ble_proto.c ../src/botbod_zephyr_app.c test_botbod_host.c
TARGET := build_test_botbod_host

.PHONY: all test clean

all: $(TARGET)

$(TARGET): $(SRCS) ../include/botbod_ble_proto.h ../include/botbod_zephyr_app.h
	$(CC) $(CFLAGS) $(INCLUDES) $(SRCS) -o $(TARGET)

test: $(TARGET)
	./$(TARGET)

clean:
	rm -f $(TARGET)
