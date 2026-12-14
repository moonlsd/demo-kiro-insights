#!/usr/bin/env node
import { App, Tags } from 'aws-cdk-lib';
import { loadConfig, NAMES } from '../lib/config';
import { KiroSideStack } from '../lib/kiro-side-stack';
import { PlatformStack } from '../lib/platform-stack';

const app = new App();
const config = loadConfig(app);
const defaultAccount = process.env.CDK_DEFAULT_ACCOUNT;
// PoC: both stacks in one account. Production: set kiroAccount / platformAccount and deploy each
// stack with credentials for its account (see docs/13-multi-account.md).
const kiroAccount = config.kiroAccount || defaultAccount;
const platformAccount = config.platformAccount || defaultAccount;

// 1. Kiro side: must be in the Kiro profile's account and Region.
new KiroSideStack(app, NAMES.kiroSideStack, {
  env: { account: kiroAccount, region: config.kiroRegion },
  description: 'Kiro Insights PoC: KMS key and secrets that Kiro reads, CSV report bucket and backfill bridge',
  config,
});

// 2. Platform: collector, ingestion pipeline, OpenSearch, archive. Any Region with CloudFront VPC origins.
new PlatformStack(app, NAMES.platformStack, {
  env: { account: platformAccount, region: config.platformRegion },
  description: 'Kiro Insights PoC: OTLP collector, OpenSearch Ingestion, OpenSearch Service and dashboards',
  config,
});

Tags.of(app).add('project', NAMES.project);
Tags.of(app).add('environment', 'poc');
