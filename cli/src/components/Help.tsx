// Usage text printed by `--help`, generated from the flag table in config.ts.
// Rendered to a string like SessionList: no hooks that need a live terminal.
import React from 'react';
import { Box, Text } from 'ink';
import { DEFAULT_CONFIG_PATH, FLAGS } from '../config.js';

const ROWS = Object.entries(FLAGS).map(([name, flag]) => ({
  label: [
    'short' in flag ? `-${flag.short}, --${name}` : `--${name}`,
    'value' in flag ? flag.value : '',
  ]
    .join(' ')
    .trim(),
  description: flag.description,
}));

const LABEL_WIDTH = Math.max(...ROWS.map((row) => row.label.length)) + 2;

export function Help() {
  return (
    <Box flexDirection="column">
      <Text>
        <Text bold>Usage:</Text> ai-ops-cli [options]
      </Text>
      <Box flexDirection="column" marginY={1}>
        <Text bold>Options:</Text>
        {ROWS.map((row) => (
          <Box key={row.label} paddingLeft={2}>
            <Box width={LABEL_WIDTH} flexShrink={0}>
              <Text color="yellow">{row.label}</Text>
            </Box>
            <Text>{row.description}</Text>
          </Box>
        ))}
      </Box>
      <Text>Flags override the config file: {DEFAULT_CONFIG_PATH}</Text>
    </Box>
  );
}
