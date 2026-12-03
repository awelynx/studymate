# 主板接线

主板是 Adafruit Feather ESP32 V2。SCD4x 使用地址 `0x62`，SSD1306 OLED 使用 `0x3C`，共用 GPIO20（SCL）与 GPIO22（SDA）。总线为 100 kHz，二者均使用 3.3 V 和共地。SCD4x 使用约 5 秒一组的周期测量，每个 16 位字都检查 Sensirion CRC‑8。

ADXL345 使用地址 `0x53`，与 OLED 和 SCD4x 并接在同一组 I²C 上。

| 模块 | 引脚与参数 |
| --- | --- |
| 舵机 MS18 | GPIO4 输出 50 Hz PWM，本玩偶保留大幅度：回位 1.50 ms、抬手 2.20 ms，外置 5 V 与主板共地。 |
| MAX98357A | GPIO25 BCLK、GPIO19 LRCLK、GPIO21 DIN，I²S 使用 16 kHz、16 bit、双声道。外置 5 V 与主板共地，扬声器接功放差分输出。 |
