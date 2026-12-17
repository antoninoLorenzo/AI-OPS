// Dispatches any transcript block to its renderer by `block.type`. User, stop
// and client-error blocks are small enough to render inline here; the richer
// tool and content blocks live in their own files. Wrapped in React.memo so a
// block whose reference did not change is not re-rendered.
import React from 'react';
import { Box, Text } from 'ink';
import { QUERY_ERROR_REASON } from '../api/events.js';
import type { Block } from '../state/sessionReducer.js';
import { TextBlock } from './TextBlock.js';
import { ReasoningBlock } from './ReasoningBlock.js';
import { ToolBlockView } from './ToolBlockView.js';
import type { ToolInfo } from '../api/client.js';

function UserBlockView({ content }: { content: string }) {
  return (
    <Box>
      <Text color="cyan">{'> '}</Text>
      <Text>{content}</Text>
    </Box>
  );
}

function StopBlockView({
  issuer,
  reason,
}: {
  issuer: 'agent' | 'user';
  reason: string;
}) {
  if (reason === QUERY_ERROR_REASON) {
    return <Text color="red">■ stopped: {reason}</Text>;
  }
  // a user stop always carries the same generic reason, so it adds nothing here.
  if (issuer === 'user') return <Text dimColor>■ stopped by user</Text>;
  return <Text dimColor>■ {reason ? `done · ${reason}` : 'done'}</Text>;
}

function ErrorBlockView({ message }: { message: string }) {
  return <Text color="red">✗ {message}</Text>;
}

function ToolListBlockView({ tools }: { tools: ToolInfo[] }) {
  return (
    <Box flexDirection="column">
      <Text bold>Available tools ({tools.length})</Text>
      {tools.map((tool) => (
        <Text key={tool.name}>
          {'  '}{tool.name}
          {tool.requires_confirmation ? <Text dimColor> (requires confirmation)</Text> : null}
        </Text>
      ))}
    </Box>
  );
}

function SkillListBlockView({ skills }: { skills: string[] }) {
  if (skills.length === 0) return <Text dimColor>No skills available</Text>;
  return (
    <Box flexDirection="column">
      <Text bold>Available skills ({skills.length})</Text>
      {skills.map((skill) => (
        <Text key={skill}>
          {'  '}{skill}
        </Text>
      ))}
    </Box>
  );
}

export const BlockView = React.memo(function BlockView({
  block,
  reasoningRevealed,
}: {
  block: Block;
  reasoningRevealed: boolean;
}) {
  switch (block.type) {
    case 'user':
      return <UserBlockView content={block.content} />;
    case 'text':
      return <TextBlock block={block} />;
    case 'reasoning':
      return <ReasoningBlock content={block.content} revealed={reasoningRevealed} />;
    case 'tool':
      return <ToolBlockView block={block} reasoningRevealed={reasoningRevealed} />;
    case 'stop':
      return (
        <StopBlockView issuer={block.issuer} reason={block.reason} />
      );
    case 'error':
      return <ErrorBlockView message={block.message} />;
    case 'tool_list':
      return <ToolListBlockView tools={block.tools} />;
    case 'skill_list':
      return <SkillListBlockView skills={block.skills} />;
    default: {
      const _never: never = block;
      return _never;
    }
  }
});
