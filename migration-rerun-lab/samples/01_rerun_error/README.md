重跑报错样例：所有步骤均未做幂等处理（CREATE TABLE / ADD COLUMN 无 IF NOT EXISTS）。
任意断点断开后从头重跑，都会在第 1 步因 device_ledger 表已存在而报错。
