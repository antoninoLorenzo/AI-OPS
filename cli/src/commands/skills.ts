import type { CommandDefinition } from './registry.js';

export const skillsCommand: CommandDefinition = {
  spec: {
    name: 'skills',
    description: 'list the skills available to the agent',
    params: [],
  },
  run: async (_args, ctx) => {
    try {
      const skills = await ctx.client.getSkills();
      ctx.dispatch({ type: 'LIST_SKILLS', skills });
    } catch (err) {
      ctx.dispatch({ type: 'COMMAND_ERROR', message: `/skills: ${(err as Error).message}` });
    }
  },
};
