#!/usr/bin/env -S npx tsx
// Executable entry point: resolve configuration, run startup against the API,
// then render the app. Any startup-fatal condition (malformed config,
// unreachable API, missing resumed conversation) prints a message and exits 1.
import React from 'react';
import { render, renderToString } from 'ink';
import { loadConfig, parseFlags, ConfigError } from './config.js';
import { fetchSessions, runStartup, StartupError } from './startup.js';
import { App } from './components/App.js';
import { Help } from './components/Help.js';
import { SessionList } from './components/SessionList.js';

// Prints a component once, without starting the interactive app.
function printOnce(node: React.ReactElement): void {
  console.log(renderToString(node, { columns: process.stdout.columns ?? 80 }));
}

async function main(): Promise<void> {
  // Configuration: CLI flags over the optional ~/.config/ai_ops/cli.json file.
  let config;
  try {
    // Before loadConfig: help must work with a missing or invalid config.
    if (parseFlags(process.argv.slice(2)).help) {
      printOnce(<Help />);
      return;
    }
    config = loadConfig();
  } catch (err) {
    if (err instanceof ConfigError) {
      console.error(err.message);
      process.exit(1);
    }
    throw err;
  }

  // Startup: reachability, conversation, model metadata.
  let startup;
  try {
    if (config.listSessions) {
      printOnce(<SessionList sessions={await fetchSessions(config)} />);
      return;
    }
    startup = await runStartup(config);
  } catch (err) {
    if (err instanceof StartupError) {
      console.error(err.message);
      process.exit(1);
    }
    throw err;
  }

  const { waitUntilExit } = render(
    <App
      client={startup.client}
      model={startup.model}
      shortId={startup.shortId}
      mode={startup.mode}
      initialEvents={startup.initialEvents}
      initialTotalTokens={startup.initialTotalTokens}
    />,
  );
  await waitUntilExit();
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
