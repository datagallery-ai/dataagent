import React from 'react';
import { Box, Text } from 'ink';
import type { ContextReading } from './StatusBar.js';
import { inkColors } from './theme.js';

export function ContextDetails({ reading, model }: { reading: ContextReading; model: string }) {
  const { limits, usage } = reading;
  const tokens = (n: number) => `${n.toLocaleString('en-US')} tokens`;
  const inputSource = usage?.source === 'reported' ? '模型回传' : '后端估算';
  const limitSource = limits?.limitSource === 'config' ? ' · 模型配置'
    : limits?.limitSource === 'profile' ? ' · 模型 profile' : '';
  const thresholdSource = limits?.maxInputTokens
    ? `${Math.round(100 * limits.summaryThreshold / limits.maxInputTokens)}%`
    : '默认值';

  return <Box flexDirection="column" marginTop={1}>
    <Text bold>/context</Text>
    <Text>Agent          主 Agent · {usage?.model || model}</Text>
    <Text>当前输入       {usage?.inputTokens != null ? `${tokens(usage.inputTokens)} · ${inputSource}` : '暂无用量'}</Text>
    <Text>输入上限       {limits?.maxInputTokens ? `${tokens(limits.maxInputTokens)}${limitSource}` : '未知'}</Text>
    <Text>常规摘要阈值   {limits ? `${tokens(limits.summaryThreshold)} · ${thresholdSource}` : '未知'}</Text>
    {limits && !limits.maxInputTokens && <Text dimColor>可设置 models.&lt;别名&gt;.max_input_tokens</Text>}
    {usage?.compacting && <Text color={inkColors.warning}>正在压缩历史消息…</Text>}
    <Text dimColor>Esc / q 返回对话</Text>
  </Box>;
}
