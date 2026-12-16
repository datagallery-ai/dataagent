-- step2_4: 最终宽表列对账门禁（单条 SELECT）
-- 本文件必须在 step2_4_stats_validation.sql 之后独立提交。
-- step2_4 只过滤行，不改变列——最终列数应与输入宽表（{{input_table}}）一致。
-- 因此直接对照输入宽表的列数，不要手工计数。
-- <catalog_columns> 由 step2_4_driver.py prepare 绑定，禁止手工替换。

SELECT
    (SELECT /*__COUNT_ALL__*/
     FROM <catalog_columns>
     WHERE <catalog_db_expr> = '{{output_database}}'
       AND <catalog_table_expr> = 'step2_4_wide_userfiltered') AS actual_cols,
    (SELECT /*__COUNT_ALL__*/
     FROM <catalog_columns>
     WHERE <catalog_db_expr> = '{{output_database}}'
       AND <catalog_table_expr> = '{{input_table}}') AS expected_cols,
    (SELECT /*__COUNT_ALL__*/
     FROM <catalog_columns>
     WHERE <catalog_db_expr> = '{{output_database}}'
       AND <catalog_table_expr> = 'step2_4_wide_userfiltered')
        = (SELECT /*__COUNT_ALL__*/
           FROM <catalog_columns>
           WHERE <catalog_db_expr> = '{{output_database}}'
             AND <catalog_table_expr> = '{{input_table}}') AS column_reconciled
FORMAT JSON;
