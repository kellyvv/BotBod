/*
 * Copyright (c) BotBod Contributors
 * BotBod 界面预览器：主机编译器与固件工具链之间的差异补丁
 *
 * 构建脚本用编译器的强制预包含选项把本文件加到每一个界面侧源文件的最前面，
 * 界面源码本身不需要、也不应该包含它。
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef UI_SIM_COMPAT_H
#define UI_SIM_COMPAT_H

/*
 * 固件按 C23 标准编译，界面源码里仍在使用 ATOMIC_VAR_INIT。
 * 固件工具链的 C 库自带的 stdatomic.h 在任何标准下都提供这个宏；
 * 而主机编译器自带的 stdatomic.h 在 C23 下已经把它删掉，不补上就会报“未声明的标识符”。
 * 低于 C23 的标准下主机的 stdatomic.h 自己会定义它，这里就不再重复定义。
 */
#if defined(__STDC_VERSION__) && __STDC_VERSION__ >= 202311L && !defined(ATOMIC_VAR_INIT)
#define ATOMIC_VAR_INIT(value) (value)
#endif

#endif /* UI_SIM_COMPAT_H */
