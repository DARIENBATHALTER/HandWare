; fast.s -- the loops that must not be C. Assembled by tools/mkfast.py (ca65) into fast.h: a block of bytes plus the
; list of words that hold addresses, so it can live anywhere inside one bank. Called with JSL, 16-bit registers;
; D and B are kept. Parameters are the words at P (offset 32), written by hw5.c before the call.
        .p816
        .a16
        .i16
        .smart
base:   brl unlz                ; 0
        .byte 0
        brl rect                ; 4
        .byte 0
        brl aim                 ; 8
        .byte 0
        brl slam                ; 12
        .byte 0
        brl glyph               ; 16
        .byte 0
        brl flip                ; 20
        .byte 0
        .res 32-(*-base)
P:
src:    .res 4                  ; 32
dst:    .res 4                  ; 36
n:      .res 2                  ; 40  unlz: bytes of input.  slam: 32-byte pieces.  glyph: shift 0..3
w:      .res 2                  ; 42
h:      .res 2                  ; 44
sskip:  .res 2                  ; 46  rect: added after each row
dskip:  .res 2                  ; 48

; --- LZ4 block: src (n bytes) -> dst, both inside their banks ---
tok     = 1
len     = 3
off     = 5
sx      = 7
end     = 9
unlz:   phb
        phk
        plb
        lda src
        clc
        adc n
        sta endv
        lda src+2
        sep #$20
        sta r1+3
        sta r2+3
        sta r3+3
        sta r4+3
        sta lit+2
        lda dst+2
        sta lit+1
        sta mat+1
        sta mat+2
        rep #$20
        ldx src
        ldy dst
        lda endv
        phd
        pha                     ; keeps the end while D moves
        tsc
        sec
        sbc #12
        tcs
        tcd
        lda 13
        sta end
next:
r1:     lda f:$000000,x
        inx
        and #$00FF
        sta tok
        lsr
        lsr
        lsr
        lsr
        beq nolit
        cmp #15
        bne litgo
litx:   sta len
r2:     lda f:$000000,x
        inx
        and #$00FF
        pha
        clc
        adc len
        sta len
        pla
        cmp #$00FF
        bne litx1
        lda len
        bra litx
litx1:  lda len
litgo:  dec
lit:    mvn #0,#0
nolit:  cpx end
        bcs done
r3:     lda f:$000000,x
        inx
        inx
        sta off
        lda tok
        and #$000F
        cmp #15
        bne matgo
matx:   sta len
r4:     lda f:$000000,x
        inx
        and #$00FF
        pha
        clc
        adc len
        sta len
        pla
        cmp #$00FF
        bne matx1
        lda len
        bra matx
matx1:  lda len
matgo:  stx sx
        clc
        adc #3
        pha
        tya
        sec
        sbc off
        tax
        pla
mat:    mvn #0,#0
        ldx sx
        bra next
done:   tsc
        clc
        adc #14
        tcs
        pld
        plb
        rtl
endv:   .res 2

; --- h rows of w bytes, src -> dst, with a skip after each row on both sides ---
rect:   phb
        phk
        plb
        sep #$20
        lda src+2
        sta rm+2
        lda dst+2
        sta rm+1
        rep #$20
        ldx src
        ldy dst
        lda h
        sta hh
        lda w
        dec
        sta ra+1
        lda sskip
        sta rs+1
        lda dskip
        sta rd+1
ra:     lda #0
rm:     mvn #0,#0
        phk
        plb
        txa
        clc
rs:     adc #0
        tax
        tya
        clc
rd:     adc #0
        tay
        dec hh
        bne ra
        plb
        rtl
hh:     .res 2

; --- the slam: 32 bytes a turn, ~12.7 cycles a word. aim sets where, for any number of slams. ---
; X runs through the source; the target is source + a constant that is added in 24 bits.
aim:    phb
        phk
        plb
        lda dst
        sec
        sbc src
        sta at
        sep #$20
        lda dst+2
        sbc #0
        sta at+2
        lda src+2
        sta sb+1
        rep #$20
        ldx #0
        ldy #16
aim1:   lda at
        sta sl+4,x
        sep #$20
        lda at+2
        sta sl+6,x
        rep #$20
        lda at
        clc
        adc #2
        sta at
        bcc aim2
        sep #$20
        inc at+2
        rep #$20
aim2:   txa
        clc
        adc #7
        tax
        dey
        bne aim1
        plb
        rtl
at:     .res 4
slam:   phb
        phk
        plb
        ldx src
        ldy n
        sep #$20
sb:     lda #0
        pha
        plb
        rep #$20
sl:
        .repeat 16, i
        lda a:i*2,x
        sta f:$123456,x
        .endrepeat
        txa
        clc
        adc #32
        tax
        dey
        beq slx
        jmp sl
slx:    plb
        rtl

; --- a letter: 2 bits a pixel, 4 bytes a row, h rows, moved right n pixels, laid over what is there ---
glyph:  phb
        phk
        plb
        lda #6
        sec
        sbc n
        sbc n
        ldx src
        ldy dst
        sep #$20
        sta gb+1                ; into the row of shifts, so many of them skipped
        lda src+2
        sta gr+3
        lda dst+2
        sta gd+1
        rep #$20
        lda h
        pha
        sep #$20
gd:     lda #0
        pha
        plb
        rep #$20
grow:   phy
        jsr gbyte
        jsr gbyte
        jsr gbyte
        jsr gbyte
        pla
        clc
        adc #160
        tay
        lda 1,s
        dec
        sta 1,s
        bne grow
        pla
        plb
        rtl
gbyte:
gr:     lda f:$000000,x
        inx
        and #$00FF
        beq gz
        xba
gb:     bra :+
:       lsr
        lsr
        lsr
        lsr
        lsr
        lsr
        xba
        ora a:0,y
        sta a:0,y
gz:     iny
        rts

; --- turn h rows of w bytes at dst inside out (a pressed key), dskip after each row ---
flip:   phb
        phk
        plb
        lda h
        sta fh+1
        lda w
        sta fw+1
        lda dskip
        sta fs+1
        ldx dst
        sep #$20
        lda dst+2
        pha
        plb
        rep #$20
fh:     ldy #0
frow:   phy
fw:     ldy #0
        sep #$20
fb1:    lda a:0,x
        eor #$FF
        sta a:0,x
        inx
        dey
        bne fb1
        rep #$20
        txa
        clc
fs:     adc #0
        tax
        ply
        dey
        bne frow
        plb
        rtl
