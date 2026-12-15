# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ============================================================================
"""Plugin-local constants for the ask-metrics sub-agent and its step-by-step tools."""

COMPONENT = "ask-metrics"
"""The ``component`` of the errors this plugin raises."""

PLUGIN_ID = "ask-metrics"
"""The plugin's ID, which names its parameters section in the Agent configuration."""

DEFAULT_ASK_METRICS_LIMIT = 10_000
"""默认取行上限，等于语义层 ``limit`` 的默认上限，默认配置下不会因取行上限截断。"""

DEFAULT_ASK_METRICS_PREVIEW_LIMIT = 5
"""回复中 ``rows_preview`` 的默认行数。"""

DEFAULT_ASK_METRICS_CELL_TRUNCATE_LENGTH = 500
"""``rows_preview`` 中单个单元格值的最大长度，超出部分以 ``...`` 结尾。"""

MAX_BUSINESS_CONTEXT_LENGTH = 4000
"""语义层接口对 ``business_context`` 的长度上限（字符）。"""

RESULT_DIR = "ask-metrics"
"""结果文件在会话输出目录下的子目录。"""

RETRIEVE_PATH = "metrics/query/retrieve"
"""语义层指标检索接口相对 ``/api/semantic/v1`` 的路径。"""

UNDERSTAND_PATH = "metrics/query/understand"
"""语义层意图理解接口相对 ``/api/semantic/v1`` 的路径。"""

COMPILE_PATH = "metrics/query/compile"
"""语义层查询编译接口相对 ``/api/semantic/v1`` 的路径。"""

MAX_SQL_LENGTH = 64_000
"""SQL 执行工具接收的一条 SQL 的最大字符数，与 ``nl2sql-react`` 的 ``execute_sql`` 相同。"""
