/*
 * Copyright (c) 2026 WISTRON, Inc.
 * SPDX-License-Identifier: Apache-2.0
 */

/* Disposable x86 boot sector: COM1 countdown, interrupt and byte echo. */
.code16
.global _start
_start:
    xorw %ax,%ax
    movw %ax,%ds
    movw %ax,%ss
    movw $0x7c00,%sp
    movw $0x3fb,%dx
    movb $0x80,%al
    outb %al,%dx
    movw $0x3f8,%dx
    movb $1,%al
    outb %al,%dx
    incw %dx
    xorb %al,%al
    outb %al,%dx
    movw $0x3fb,%dx
    movb $3,%al
    outb %al,%dx
    movw $marker,%si
    call puts
    xorw %ax,%ax
    int $0x1a
    movw %dx,%bp
countdown:
    movw $0x3fd,%dx
    inb %dx,%al
    testb $1,%al
    jnz interrupted
    xorw %ax,%ax
    int $0x1a
    subw %bp,%dx
    cmpw $182,%dx
    jb countdown
    movw $expired,%si
    jmp announce
interrupted:
    movw $0x3f8,%dx
    inb %dx,%al
    movw $recovery,%si
announce:
    call puts
echo:
    movw $0x3fd,%dx
    inb %dx,%al
    testb $1,%al
    jz echo
    movw $0x3f8,%dx
    inb %dx,%al
    call put
    jmp echo
puts:
    lodsb
    testb %al,%al
    jz end
    call put
    jmp puts
put:
    pushw %ax
    movw $0x3fd,%dx
wait:
    inb %dx,%al
    testb $32,%al
    jz wait
    popw %ax
    movw $0x3f8,%dx
    outb %al,%dx
end:
    ret
marker: .asciz "BOOT: interrupt within 10s\r\n"
recovery: .asciz "RECOVERY\r\n"
expired: .asciz "NORMAL\r\n"
.org 510
.word 0xaa55
