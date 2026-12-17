// /tools — lists the tools available to the agent in the transcript.
import type { CommandDefinition } from './registry.js';

export const toolsCommand: CommandDefinition = {
  spec: {
    name: 'tools',
    description: 'list available tools',
    params: [],
  },
  run: async (_args, ctx) => {
    try {
      const { tools } = await ctx.client.getTools();
      ctx.dispatch({ type: 'LIST_TOOLS', tools });
    } catch (err) {
      ctx.dispatch({ type: 'COMMAND_ERROR', message: `/tools: ${(err as Error).message}` });
    }
  },
};
