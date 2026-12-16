-- step2_1: 合表行数、用户键与列对账门禁（单条 SELECT）
-- 本文件必须在 step2_1_wide_joined CREATE 完成后独立提交。
-- 期望列清单由 step2_1_expand_sql.py 以字面量内联（禁止手写），列对账在仓内完成；
-- 结果由 step2_1_verify_gate.py 判定，禁止肉眼比对。
-- <catalog_columns> 由 step2_1_driver.py 展开时按工作区 data_source.json 自动绑定为当前仓列元数据表。

SELECT
    /*__COUNT_ALL__*/ AS n_rows,
    /*__UNIQ_USER__*/ AS n_user_id,
    /*__USER_KEY_UNIQUE__*/ AS user_key_unique,
    (SELECT /*__COUNT_ALL__*/ FROM {{output_database}}.<user_table>) AS expected_rows,
    /*__ROW_COUNT_UNCHANGED__*/ AS row_count_unchanged,
    /*__EXPECTED_COLUMN_COUNT__*/ AS expected_column_count,
    (SELECT /*__COUNT_ALL__*/
       FROM <catalog_columns>
      WHERE <catalog_db_expr> = '{{output_database}}'
        AND <catalog_table_expr> = 'step2_1_wide_joined') AS actual_column_count,
    /*__COLUMN_RECON__*/ AS column_reconciliation_ok
FROM {{output_database}}.step2_1_wide_joined
FORMAT JSON;
