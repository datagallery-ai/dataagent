-- step2_4: 用户清洗（`<warehouse>`）
-- 过滤画像角色列（scene_binding 里有且 schema 可解析的那些，如 <age> / <gender>）为空或空字符串的用户；
-- 场景数据没有这些列时不过滤，原样通过。
-- 输入: {{input_table}}（默认 step2_3_wide_cleaned；step2_3b 生效时为 step2_3b_wide_semantic）
-- 输出: step2_4_wide_userfiltered
-- 本模板只由 step2_4_driver.py prepare 展开绑定，禁止手工替换占位符。

/*__MATERIALIZE_HEAD__*/
SELECT *
FROM {{output_database}}.{{input_table}}
{{user_filter_clause}};
