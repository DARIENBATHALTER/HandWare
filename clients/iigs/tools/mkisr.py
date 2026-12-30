#!/usr/bin/env python3
"""mkisr.py -- assemble the IIgs SCC channel-B receive interrupt handler.

Emits clients/iigs/src/isr.h: a byte array plus the offsets the client patches at
runtime (ring bank, head/tail/ring offsets within that bank, the previous
vector to chain to). The handler is installed with SetVector(sccIntHnd) and
installed with GS/OS ALLOC_INTERRUPT (IIgs Tech Note #18: never SetVector
$0009 directly). GS/OS calls it with JSL in native mode for interrupts the
ROM did not claim; it returns RTL with carry clear when it serviced a
channel-B receive and carry set when the interrupt was not ours.

    PHP / REP #$30 / PHA / PHX / PHB            save what we touch
    SEP #$20                                    8-bit A for the SCC
    LDA #0 ; STA $E0C038 ; LDA $E0C038          RR0 of channel B
    AND #1 ; BEQ notmine                        no byte waiting -> not ours
    LDA #bank ; PHA ; PLB                       DBR = ring bank
  loop:
    LDA #0 ; STA $E0C038 ; LDA $E0C038          RR0
    AND #1 ; BEQ done                           no char -> done
    LDA $E0C03A                                 the byte
    LDX head ; STA ring,X ; INX                 ring[head++]
    CPX #$4000 ; BNE nowrap ; LDX #0            wrap at 16384
  nowrap:
    CPX tail ; BEQ loop                         full: drop, don't advance
    STX head ; BRA loop
  done:
    LDA #$38 ; STA $E0C038                      reset highest IUS
    PLB ; REP #$30 ; PLX ; PLA ; PLP ; CLC ; RTL
  notmine:
    PLB ; REP #$30 ; PLX ; PLA ; PLP ; SEC ; RTL
"""
code = bytearray()
patch = {}
labels = {}
fix = []                      # (position, label, kind)

def emit(*b): code.extend(b)
def label(n): labels[n] = len(code)
def abs16(name):              # 16-bit absolute operand, patched at runtime
    patch[name] = len(code); emit(0, 0)
def branch(op, target):       # 8-bit relative, fixed up below
    emit(op); fix.append((len(code), target)); emit(0)

emit(0x08)                    # PHP
emit(0xC2, 0x30)              # REP #$30
emit(0x48)                    # PHA
emit(0xDA)                    # PHX
emit(0x8B)                    # PHB
emit(0xE2, 0x20)              # SEP #$20
# Claim the interrupt from RR0 bit0 (a channel-B byte is waiting), not from
# RR3: MAME's SCC numbers RR3's pending bits differently from the datasheet,
# and a wrong test here chains to the ROM handler with the IRQ still asserted
# -- an interrupt storm that freezes the machine (that was v2's first boot).
emit(0xA9, 0x00)              # LDA #0
emit(0x8F, 0x38, 0xC0, 0xE0)  # STA $E0C038   (pointer 0)
emit(0xAF, 0x38, 0xC0, 0xE0)  # LDA $E0C038   RR0
emit(0x29, 0x01)              # AND #1        Rx char available?
branch(0xF0, "notmine")       # BEQ notmine
emit(0xA9); patch["bank"] = len(code); emit(0)   # LDA #bank
emit(0x48)                    # PHA
emit(0xAB)                    # PLB
emit(0xEE); abs16("count")    # INC count (8-bit; diagnostics)
emit(0xA9, 0x01)              # LDA #1
emit(0x8F, 0x38, 0xC0, 0xE0)  # STA $E0C038   (pointer -> RR1)
emit(0xAF, 0x38, 0xC0, 0xE0)  # LDA $E0C038   RR1
emit(0x29, 0x20)              # AND #$20      rx overrun
emit(0x0D); abs16("ovr")      # ORA ovr
emit(0x8D); abs16("ovr")      # STA ovr       (latched)
label("loop")
emit(0xA9, 0x00)              # LDA #0
emit(0x8F, 0x38, 0xC0, 0xE0)  # STA $E0C038
emit(0xAF, 0x38, 0xC0, 0xE0)  # LDA $E0C038
emit(0x29, 0x01)              # AND #1
branch(0xF0, "done")          # BEQ done
# RR1 of the byte at the top of the FIFO, sampled per byte: the overrun bit
# belongs to the character that overflowed, so an entry-time sample misses it.
emit(0xA9, 0x01)              # LDA #1
emit(0x8F, 0x38, 0xC0, 0xE0)  # STA $E0C038   (pointer -> RR1)
emit(0xAF, 0x38, 0xC0, 0xE0)  # LDA $E0C038   RR1
emit(0x29, 0x70)              # AND #$70      parity | overrun | framing
emit(0x0D); abs16("ovr")      # ORA ovr
emit(0x8D); abs16("ovr")      # STA ovr       (latched)
emit(0xAF, 0x3A, 0xC0, 0xE0)  # LDA $E0C03A
emit(0xAE); abs16("head")     # LDX head
emit(0x9D); abs16("ring")     # STA ring,X
emit(0xE8)                    # INX
emit(0xE0, 0x00, 0x40)        # CPX #$4000    (16 KB ring: a whole frame fits)
branch(0xD0, "nowrap")        # BNE nowrap
emit(0xA2, 0x00, 0x00)        # LDX #0
label("nowrap")
emit(0xEC); abs16("tail")     # CPX tail
branch(0xD0, "store")         # BNE store
emit(0xEE); abs16("drops")    # INC drops  (full: count and drop)
branch(0x80, "loop")          # BRA loop
label("store")
emit(0x8E); abs16("head")     # STX head
branch(0x80, "loop")          # BRA loop
label("done")
emit(0xA9, 0x38)              # LDA #$38
emit(0x8F, 0x38, 0xC0, 0xE0)  # STA $E0C038
emit(0xAB)                    # PLB
emit(0xC2, 0x30)              # REP #$30
emit(0xFA)                    # PLX
emit(0x68)                    # PLA
emit(0x28)                    # PLP
emit(0x18)                    # CLC
emit(0x6B)                    # RTL
label("notmine")
emit(0xAB)                    # PLB
emit(0xC2, 0x30)              # REP #$30
emit(0xFA)                    # PLX
emit(0x68)                    # PLA
emit(0x28)                    # PLP
emit(0x38)                    # SEC   (not ours: GS/OS tries the next handler)
emit(0x6B)                    # RTL
patch["old"] = 0              # (no chaining: installed via ALLOC_INTERRUPT)

for pos, target in fix:
    rel = labels[target] - (pos + 1)
    assert -128 <= rel <= 127, (target, rel)
    code[pos] = rel & 0xFF

# two STX/LDX head sites: record both
head_sites = [i for i in range(len(code) - 2) if code[i] in (0xAE, 0x8E) and False]
out = ["/* isr.h -- generated by tools/mkisr.py; do not edit by hand. */",
       "#define ISR_LEN %d" % len(code),
       "#define ISR_P_BANK %d" % patch["bank"],
       "#define ISR_P_OLD  %d" % patch["old"]]
# collect every patch site by name (head appears twice: LDX and STX)
sites = {"head": [], "tail": [], "ring": [], "count": [], "ovr": [], "drops": []}
# rebuild by scanning the emit order: we recorded only the last site per name in `patch`;
# find all by pattern instead
i = 0
while i < len(code):
    op = code[i]
    if op == 0xAE and i + 2 < len(code): sites["head"].append(i + 1); i += 3; continue
    if op == 0x8E and i + 2 < len(code): sites["head"].append(i + 1); i += 3; continue
    if op == 0x9D and i + 2 < len(code): sites["ring"].append(i + 1); i += 3; continue
    if op == 0xEC and i + 2 < len(code): sites["tail"].append(i + 1); i += 3; continue
    if op == 0xEE and i + 2 < len(code):
        # INC abs: the first site is `count`, the second `drops` (emit order)
        (sites["count"] if not sites["count"] else sites["drops"]).append(i + 1); i += 3; continue
    if op == 0x0D and i + 2 < len(code): sites["ovr"].append(i + 1); i += 3; continue
    if op == 0x8D and i + 2 < len(code): sites["ovr"].append(i + 1); i += 3; continue
    # skip operands of the other opcodes we use
    if op in (0x08, 0x48, 0xDA, 0x8B, 0xAB, 0xFA, 0x68, 0x28, 0x18, 0x38, 0x6B, 0xE8): i += 1
    elif op in (0xC2, 0xE2, 0xA9, 0x29, 0xF0, 0xD0, 0x80): i += 2
    elif op in (0xE0, 0xA2): i += 3
    elif op in (0x8F, 0xAF, 0x5C): i += 4
    else: raise SystemExit("unknown opcode in scan: %02X at %d" % (op, i))
for name, lst in sites.items():
    out.append("#define ISR_N_%s %d" % (name.upper(), len(lst)))
    out.append("static const int isr_p_%s[] = { %s };" % (name, ", ".join(map(str, lst))))
out.append("static const unsigned char isr_code[ISR_LEN] = {")
for k in range(0, len(code), 16):
    out.append("    " + ", ".join("0x%02X" % b for b in code[k:k+16]) + ",")
out.append("};")
open("isr.h", "w").write("\n".join(out) + "\n")
print("isr.h: %d bytes; head sites %s ring %s tail %s bank@%d old@%d" %
      (len(code), sites["head"], sites["ring"], sites["tail"], patch["bank"], patch["old"]))
