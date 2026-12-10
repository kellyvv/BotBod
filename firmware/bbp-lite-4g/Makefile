CC ?= cc
AR ?= ar

CFLAGS_COMMON = -std=c99 -Wall -Wextra -Werror -pedantic -Iinclude
CFLAGS_RELEASE = $(CFLAGS_COMMON) -O2
CFLAGS_ASAN = $(CFLAGS_COMMON) -g -O1 -fsanitize=address,undefined -fno-omit-frame-pointer

BUILD_DIR = build
OBJ_REL_DIR = $(BUILD_DIR)/obj_rel
OBJ_ASAN_DIR = $(BUILD_DIR)/obj_asan

CORE_SRCS = \
	src/bbp_types.c \
	src/bbp_audio.c \
	src/bbp_json.c \
	src/bbp_codec.c \
	src/bbp_queue.c \
	src/bbp_client.c

CORE_OBJS_REL = $(patsubst src/%.c,$(OBJ_REL_DIR)/%.o,$(CORE_SRCS))
CORE_OBJS_ASAN = $(patsubst src/%.c,$(OBJ_ASAN_DIR)/%.o,$(CORE_SRCS))

LIB_REL = $(BUILD_DIR)/libbbp_lite.a
CLI_BIN = $(BUILD_DIR)/bbp_cli
TEST_BIN_REL = $(BUILD_DIR)/test_bbp_lite
TEST_BIN_ASAN = $(BUILD_DIR)/test_bbp_lite_asan

.PHONY: all cli test asan clean

all: $(LIB_REL) $(CLI_BIN)

cli: $(CLI_BIN)

$(OBJ_REL_DIR)/%.o: src/%.c
	@mkdir -p $(OBJ_REL_DIR)
	$(CC) $(CFLAGS_RELEASE) -c $< -o $@

$(OBJ_ASAN_DIR)/%.o: src/%.c
	@mkdir -p $(OBJ_ASAN_DIR)
	$(CC) $(CFLAGS_ASAN) -c $< -o $@

$(LIB_REL): $(CORE_OBJS_REL)
	@mkdir -p $(BUILD_DIR)
	$(AR) rcs $@ $^

$(CLI_BIN): src/bbp_cli.c $(LIB_REL)
	@mkdir -p $(BUILD_DIR)
	$(CC) $(CFLAGS_RELEASE) $< $(LIB_REL) -o $@

$(TEST_BIN_REL): tests/test_bbp_lite.c $(LIB_REL)
	@mkdir -p $(BUILD_DIR)
	$(CC) $(CFLAGS_RELEASE) $< $(LIB_REL) -o $@

$(TEST_BIN_ASAN): tests/test_bbp_lite.c $(CORE_OBJS_ASAN)
	@mkdir -p $(BUILD_DIR)
	$(CC) $(CFLAGS_ASAN) $< $(CORE_OBJS_ASAN) -o $@

asan: $(TEST_BIN_ASAN)
	./$(TEST_BIN_ASAN)

test: all $(TEST_BIN_REL) asan
	./$(TEST_BIN_REL)
	./$(CLI_BIN) emit-all-primitives >/dev/null
	./$(CLI_BIN) simulate-offline --capacity 3 --push 5 >/dev/null

clean:
	rm -rf $(BUILD_DIR)
