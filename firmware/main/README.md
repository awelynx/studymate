# 主板接线

主板是 Adafruit Feather ESP32 V2。SCD4x 使用地址 `0x62`，SSD1306 OLED 使用 `0x3C`，共用 GPIO20（SCL）与 GPIO22（SDA）。总线为 100 kHz，二者均使用 3.3 V 和共地。SCD4x 使用约 5 秒一组的周期测量，每个 16 位字都检查 Sensirion CRC‑8。

以下是台架留给后续的接线参数。本轮固件只初始化 I²C。

| 模块 | 台架引脚与参数 |
| --- | --- |
| 舵机 MS18 | GPIO4 输出 50 Hz PWM，台架验证的脉宽约为 1.50–1.65 ms，外置 5 V 与主板共地。 |
| MAX98357A | GPIO25 BCLK、GPIO19 LRCLK、GPIO21 DIN，台架以 16 kHz、16 bit、双声道 I²S 验证。外置 5 V 与主板共地，扬声器接功放差分输出。 |
| 按键 | OLED A/B/C 预留 GPIO15/32/14，独立按键预留 GPIO33。 |
