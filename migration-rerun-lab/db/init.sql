-- 换版演练样例数据（可重复执行：先清空再重建 switchdemo schema）
-- 现行台账 6 台设备；候选台账改为 5 台：
--   * A-1001..A-1004 保留（站点名称改为中心站）
--   * A-1005、A-1006 在新版中移除
--   * A-2001 为新增设备

DROP SCHEMA IF EXISTS switchdemo CASCADE;
CREATE SCHEMA switchdemo;

CREATE TABLE switchdemo.device_ledger_current (
    device_no text PRIMARY KEY,
    site      text NOT NULL
);

CREATE TABLE switchdemo.device_ledger_candidate (
    device_no text PRIMARY KEY,
    site      text NOT NULL
);

INSERT INTO switchdemo.device_ledger_current (device_no, site) VALUES
    ('A-1001', '北区一号站'),
    ('A-1002', '北区二号站'),
    ('A-1003', '南区一号站'),
    ('A-1004', '南区二号站'),
    ('A-1005', '西区一号站'),
    ('A-1006', '西区二号站');

INSERT INTO switchdemo.device_ledger_candidate (device_no, site) VALUES
    ('A-1001', '北区中心站'),
    ('A-1002', '北区中心站'),
    ('A-1003', '南区中心站'),
    ('A-1004', '南区中心站'),
    ('A-2001', '东区新站');

-- 巡检表的外键在换版事务内被重新指向新台账；已登记的行本身不动。
-- 外键用 ALTER 建（不内联），换版用同名重建，约束名保持稳定。
CREATE TABLE switchdemo.inspection_log (
    id           bigserial PRIMARY KEY,
    device_no    text NOT NULL,
    note         text NOT NULL DEFAULT '',
    inspected_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE switchdemo.inspection_log
    ADD CONSTRAINT inspection_log_device_fk
    FOREIGN KEY (device_no)
    REFERENCES switchdemo.device_ledger_current (device_no);

-- 设备详情视图：查询方只依赖这个稳定视图名，换版后定义指向新台账。
CREATE VIEW switchdemo.device_detail AS
SELECT l.device_no,
       l.site,
       count(i.id)::int       AS inspection_count,
       max(i.inspected_at)    AS last_inspected_at
FROM switchdemo.device_ledger_current l
LEFT JOIN switchdemo.inspection_log i ON i.device_no = l.device_no
GROUP BY l.device_no, l.site;

-- 换版历史（页面展示总用时；失败记录在回滚后另开连接写入）。
CREATE TABLE switchdemo.switch_history (
    id                   bigserial PRIMARY KEY,
    attempted_at         timestamptz NOT NULL DEFAULT now(),
    outcome              text NOT NULL,
    elapsed_ms           numeric NOT NULL,
    lock_wait_ms         numeric NOT NULL,
    missing_devices      text[] NOT NULL DEFAULT '{}',
    preserved_inspections integer NOT NULL DEFAULT 0,
    detail               text NOT NULL DEFAULT ''
);

-- 初始化标记：应用启动时据此判断是否需要写入样例（换版后候选表消失也不重灌）。
CREATE TABLE switchdemo.demo_meta (
    initialized_at timestamptz NOT NULL DEFAULT now(),
    label          text NOT NULL DEFAULT 'switchdemo-v1'
);

INSERT INTO switchdemo.demo_meta (label) VALUES ('switchdemo-v1');
