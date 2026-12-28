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
"""ask-metrics plugin package.

Self-contained implementation of the ask-metrics plugin, which is a compiled
sub-agent plus three step-by-step tools:

- parameters: :mod:`ask_metrics.config` (the Agent configuration's
  ``ask-metrics/.plugin.yaml params`` section) and the dialects it accepts
  (:mod:`ask_metrics.dialects`)
- semantic layer: :mod:`ask_metrics.retrieve` (``POST metrics/query/retrieve``)
- bind parameters: :mod:`ask_metrics.bind`
- execution: :mod:`ask_metrics.executor` and :mod:`ask_metrics.result_file`
- reply: :mod:`ask_metrics.payload`
- intent stage and compilation of the step-by-step tools:
  :mod:`ask_metrics.intent` (``POST metrics/query/understand``) and
  :mod:`ask_metrics.compile` (``POST metrics/query/compile``, then the bind
  parameters written into the SQL)
- what the tools share: :mod:`ask_metrics.settings`

The compiled-subagent factory (``subagents/ask_metrics.py``) assembles them; the
``understand_metrics``/``compile_metrics``/``execute_metrics`` tool entrypoints
live in ``tools/`` at the plugin root, one file each.
"""

from ask_metrics.config import AskMetricsConfig

__all__ = ["AskMetricsConfig"]
