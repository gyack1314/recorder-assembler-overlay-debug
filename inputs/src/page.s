section capture window
export start_capture
import common_return
start_capture: jmp finish
early: jmp common_return
nop
nop
nop
finish: loadConst sample_period
mark 1
ret
pool align 4
sample_period: byte 11
section calibrate window
adjust: mark 2
jmp calibrate_end
reserve 18
calibrate_end: ret
