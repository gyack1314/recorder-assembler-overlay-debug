section fixed
export irq, begin
import start_capture
begin: jmp start_capture
reserve 8
irq: mark 9
ret
section common
export common_return
common_return: ret
section data
export data_table
data_table: byte 0
