import { z } from 'zod';

export const contextWindowSchema = z.object({
  maxInputTokens: z.number().int().positive().nullable(),
  limitSource: z.enum(['config', 'profile']).optional(),
  summaryThreshold: z.number().int().nonnegative(),
});
export const contextUsageSchema = contextWindowSchema.extend({
  inputTokens: z.number().int().nonnegative().nullable(),
  model: z.string().nullable(),
  source: z.enum(['reported', 'estimated']),
  compacting: z.boolean(),
});
export type ContextWindow = z.infer<typeof contextWindowSchema>;
export type ContextUsage = z.infer<typeof contextUsageSchema>;
