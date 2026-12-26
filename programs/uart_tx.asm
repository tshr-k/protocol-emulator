; UART 8N1 transmitter at 115,200 baud.
; The host pushes one byte per TX FIFO word.

.period    417          ; 48 MHz / 115,200 = 416.67 cycles per bit (0.08% slow)
.out_pins  0, 1
.set_pins  0, 1
.out_shift right        ; LSB first

        set    pins, 1     ; line idles high
        set    pindirs, 1  ; drive the pin
idle:   pull               ; wait for the next byte
        time   start       ; D <- now + P: re-anchor after idle time
frame:  set    x, 7        ; 8 data bits
        set.at pins, 0     ; start bit at D, then D += P
bit:    out.at pins, 1     ; data bit at D, then D += P
        jmp    x--, bit
        set.at pins, 1     ; stop bit at D, then D += P
        jmp    !txe, next  ; another byte queued: keep the schedule
        waitd              ; hold the stop bit for a full period
        jmp    idle
next:   pull
        jmp    frame
