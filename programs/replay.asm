; Capture replay. Each TX FIFO word is a delta in cycles (high byte) and the pin values (low
; byte); OUT's DADD shifts the delta left by SCALE.

.period    0            ; .at never moves D itself
.out_pins  0, 8
.out_shift left         ; delta byte first

        time   start       ; D <- now
loop:   pull               ; next replay word
        out    dadd, 8     ; D += delta << SCALE
        out.at pins, 8     ; pins change exactly at D
        jmp    loop
