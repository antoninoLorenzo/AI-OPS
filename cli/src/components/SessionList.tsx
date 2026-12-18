// One-shot listing printed by `--list-sessions`. Non-interactive: it is rendered
// to a string, so it must not rely on hooks that need a live terminal.
import React from 'react';
import { Box, Text } from 'ink';
import type { SessionIdentifierList } from '../api/client.js';

export function SessionList({ sessions }: { sessions: SessionIdentifierList }) {
  if (sessions.length === 0) return <Text dimColor>No sessions found.</Text>;

  // Pad ids to the widest one so that titles line up.
  const idWidth = Math.max(...sessions.map((s) => `#${s.short_id}`.length));

  return (
    <Box flexDirection="column">
      {sessions.map((s) => (
        <Text key={s.short_id} wrap="truncate">
          <Text color="yellow">{`#${s.short_id}`.padEnd(idWidth)}</Text>
          {/* Titles are cut from user messages and may contain newlines. */}
          {`  ${s.title.replace(/\s+/g, ' ')}`}
        </Text>
      ))}
    </Box>
  );
}
