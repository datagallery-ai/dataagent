-- step2_4: 最终宽表标签与用户键门禁（单条 SELECT）
-- 本文件必须在 step2_4_wide_userfiltered CREATE 完成后独立提交。
-- 占位符由 step2_4_driver.py prepare 绑定，禁止手工替换。

SELECT
    /*__COUNT_ALL__*/ AS n_rows,
    /*__UNIQ_USER__*/ AS n_users,
    /*__USER_KEY_UNIQUE__*/ AS user_key_unique,
    /*__LABEL_MISSING_COUNT__*/ AS n_label_missing,
    /*__LABEL_INVALID_COUNT__*/ AS n_label_invalid,
    /*__N_POS__*/ AS n_pos,
    /*__N_NEG__*/ AS n_neg
FROM {{output_database}}.step2_4_wide_userfiltered
FORMAT JSON;
