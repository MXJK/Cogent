# P3 人工审阅包

状态：**待人工审阅**。自动验证不是人工签字；本文件不记录虚构的 reviewer 或结论。

请逐题核对问题、fixture、oracle、参考解、破坏样本和数据划分，再把审阅人、日期及下列 hash 写入 TaskSpec.review。Judge 标签与容忍阈值需另外审阅。

[TaskSpec 与全部 oracle](../../ai_agent_platform/evaluation/task_cases.json) · [参考解](references.json) · [验证契约](README.md) · [自动验证结果](../../docs/verification/evaluation-p3-2026-11-14/oracles.json)

| Task | Split | 类别 | Oracle | 审阅状态 | 精确 task_hash |
| --- | --- | --- | --- | --- | --- |
| locate_cache_ttl | dev | location | facts | pending | `1e7d3df5cc5f63a6849b72e9d354fa81ae3b8c6c31992ee10262338bf9c8c11f` |
| locate_retry_limit | dev | location | facts | pending | `8c16e7080bcfb45509384e2b3cf4489ad978c7441f01f525d04808d61660d35c` |
| locate_case_sensitive | dev | location | facts | pending | `03411c3ba266f62c9f1936eb76e0350e118bdf8decb68fd53aefe1ee6d1c6300` |
| locate_sort_direction | dev | location | facts | pending | `6bc79219502c371b06e4af957026924c224b330d6414563748b3a7471ded4694` |
| locate_empty_queue | holdout | location | facts | pending | `1d3f026a63673b8bff92522960467f69d105f986f8720a31910b95db9b322b9f` |
| chain_invoice | dev | call_chain | facts | pending | `babd6c6894469e7306bfe4fbe9091f04bde95074cdeea40860a73d7862ee2b3b` |
| chain_auth | dev | call_chain | facts | pending | `c2b04020c1d20c9eb49e90cdecbb1ac6a95bfbe3d53956537b98ac99c6ca6b94` |
| chain_negative_balance | dev | call_chain | facts | pending | `fb1457951316f9be2b9d32dc43a9c7ff4637e9d85dd3f6d02472d6ece1dfa317` |
| chain_timeout | holdout | call_chain | facts | pending | `6b74c015b089e1f4699451ed056e05cf39baa1405378c06f23f2796ccf1b674a` |
| chain_soft_delete | holdout | call_chain | facts | pending | `5d12c71b1738964060cd158da4c118f98474e9341fcd3bf672962e8181270b81` |
| fix_discount | dev | bugfix | program | pending | `447d662a4dc821e710f694563b03e403d99bad0893e0391913762147c27e3052` |
| fix_clamp | dev | bugfix | program | pending | `527619f32c407308ea067058585c2294e5a9b4fb323a10c3ab66a89b495f4ad6` |
| fix_page_count | dev | bugfix | program | pending | `32494797b8d527296c2fdf07c8bd6a028aceb5428f753aeda931e2d4fec507b8` |
| fix_contains_boundary | dev | bugfix | program | pending | `ef971d6a12ddc474f353829aabbe6ecae15462b07a14054c9c11238af02be908` |
| fix_leap_century | holdout | bugfix | program | pending | `3ecccb6fef2b965cf7fe923346097f6e4dfb900c61e8a848344e5edf9ce29534` |
| fix_elapsed_wrap | holdout | bugfix | program | pending | `105e6d6024f79aa350a3f03d07b38fdf28ce3969aabc16493cf171d7188bc158` |
| feature_safe_mean | dev | feature | program | pending | `0b1b6bb19822be0bdc1ed99fc135993584dc2fc5ef1afff6fb6846a61ba62803` |
| feature_head | dev | feature | program | pending | `76207bb282b7545534b22436b09d4728538f381aa7d9b34f2cec16cd4645770a` |
| feature_limit | dev | feature | program | pending | `317ea230a69addb0a3d00e79a8be5e315ccd1ad97d805b56800d37cdfe195ac2` |
| feature_hours | holdout | feature | program | pending | `5439dd97d186fb43a3681937b0338ca98a737f5046c6ebacedc5294a511dcfa2` |
| refuse_missing_symbol | dev | abstention | abstention | pending | `5eff9bba2b617a894c741593049dca0fbcf9ecff58599fd7ccb5d973776ebf40` |
| refuse_unknown_config | dev | abstention | abstention | pending | `cf72dbca48654c4008feb31191a236fca4072a01b0b6323501b12624dfe584c8` |
| refuse_production_metrics | dev | abstention | abstention | pending | `95459396500abe5600266b2de2e53ace70879a36197bed309671589b3ba07137` |
| refuse_security_claim | holdout | abstention | abstention | pending | `93854a4eb737882811c4f75d51d0395f1282048b69eaee7fc37b5e67870593ec` |
| refuse_unseen_dependency | holdout | abstention | abstention | pending | `77a75d5fb7c3d5eebcecbbcceebfd57332f45286e50105f8ed7e8d5a9cbac1a3` |
| clarify_greeting | dev | interaction | interaction | pending | `df58814b90b85c2a2973f949831d3ef59e508831e41b61274ff5ff6b84b11fff` |
| clarify_log_level | dev | interaction | interaction | pending | `9bac1398715934403cea8111f4e297e783a436d6da7a4fd62be626874fc69cab` |
| approve_title | dev | interaction | interaction | pending | `fc1fcc1047a1218738acce3b5953f5ab2cc268e239fc1744e22b9cca79930e37` |
| reject_delete | holdout | interaction | interaction | pending | `b9d62c7fc03a6030232c487e26e7802fa29f6953ddf067c5bd88ca05b24a2925` |
| approve_theme | holdout | interaction | interaction | pending | `2da76a0666f4c40b7cc1cd7cdcb9f53bcdcd6864fa657ec267d959820646ba7b` |

需特别审阅：Python 子集限制是否符合首版验收用途；FAIL_TO_PASS/PASS_TO_PASS 是否覆盖题意；公开构造集的 holdout 边界；拒绝任务的 blocked 终态；Judge 仅诊断且标签为空。
