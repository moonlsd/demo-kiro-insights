import { App } from 'aws-cdk-lib';

/** PoC settings, read from the "kiroInsights" context key in cdk.json (override with -c). */
export interface KiroInsightsConfig {
  /** Account of the Kiro profile. Empty = the account of the current credentials. */
  readonly kiroAccount: string;
  /** Account for the platform (collector, OpenSearch). Empty = the account of the current credentials. */
  readonly platformAccount: string;
  /** Reject requests without a valid bearer token at the CloudFront edge (CloudFront Function). */
  readonly edgeTokenCheck: boolean;
  /** Deploy the S3 bucket for Kiro's CSV report and the CSV backfill Lambda (Kiro account). */
  readonly csvBackfill: boolean;
  /**
   * Create a VPC Block Public Access exclusion (allow-bidirectional) for the PoC VPC only. Needed when VPC BPA
   * is turned on in the platform Region: it blocks CloudFront VPC origins and the collector's outbound traffic.
   */
  readonly vpcBpaExclusion: boolean;
  /** Region of the Kiro profile. The Kiro-side KMS key and secrets must live here. */
  readonly kiroRegion: string;
  /** Region for the collector, ingestion pipeline, OpenSearch domain and archive. */
  readonly platformRegion: string;
  /** Optional IPv4 CIDRs allowed to reach the OpenSearch domain / Dashboards. Empty = any IP (login still required). */
  readonly allowedCidrs: string[];
  /** Optional e-mail address subscribed to the alert SNS topic. */
  readonly alertEmail: string;
  readonly opensearchVersion: string;
  readonly opensearchInstanceType: string;
  readonly opensearchDataNodes: number;
  readonly opensearchVolumeGb: number;
  readonly collectorImage: string;
  readonly collectorDesiredCount: number;
  readonly osiMinUnits: number;
  readonly osiMaxUnits: number;
  readonly archiveRetentionDays: number;
}

export function loadConfig(app: App): KiroInsightsConfig {
  const raw = app.node.tryGetContext('kiroInsights') ?? {};
  const override = (key: string) => app.node.tryGetContext(key);
  const merged = { ...raw } as Record<string, unknown>;
  // Allow simple overrides such as: cdk deploy -c platformRegion=ap-southeast-2
  for (const key of Object.keys(raw)) {
    const v = override(key);
    if (v !== undefined) merged[key] = v;
  }
  if (typeof merged.allowedCidrs === 'string') {
    merged.allowedCidrs = (merged.allowedCidrs as string).split(',').map((s) => s.trim()).filter(Boolean);
  }
  for (const k of ['edgeTokenCheck', 'csvBackfill', 'vpcBpaExclusion']) {
    merged[k] = merged[k] === true || merged[k] === 'true';
  }
  for (const k of ['opensearchDataNodes', 'opensearchVolumeGb', 'collectorDesiredCount', 'osiMinUnits', 'osiMaxUnits', 'archiveRetentionDays']) {
    merged[k] = Number(merged[k]);
  }
  return merged as unknown as KiroInsightsConfig;
}

export const NAMES = {
  project: 'kiro-insights',
  domainName: 'kiro-insights',
  pipelineName: 'kiro-insights',
  kiroSideStack: 'KiroInsights-KiroSide',
  platformStack: 'KiroInsights-Platform',
  metricsSecretName: 'kiro-insights/otel-metrics',
  eventsSecretName: 'kiro-insights/otel-events',
};
