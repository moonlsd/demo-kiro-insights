import * as path from 'path';
import { CfnOutput, Duration, RemovalPolicy, SecretValue, Stack, StackProps } from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as s3n from 'aws-cdk-lib/aws-s3-notifications';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import { Construct } from 'constructs';
import { KiroInsightsConfig, NAMES } from './config';

export interface KiroSideStackProps extends StackProps {
  readonly config: KiroInsightsConfig;
}

const ROOT = path.join(__dirname, '..', '..');
export const CSV_PREFIX = 'kiro/';

/**
 * Resources that must be in the Kiro profile's account and Region:
 *  - a customer managed KMS key that Kiro may use to decrypt, only through Secrets Manager
 *  - one secret per OpenTelemetry export (metrics and real-time events)
 *  - (csvBackfill) the S3 bucket for Kiro's daily CSV report, and a Lambda that converts each
 *    report into the same OTLP datapoints and posts them to the collector, to fill gaps
 *
 * The secrets are created with a placeholder value. scripts/kiro_poc.py sync-kiro-secrets
 * writes the real endpoint and bearer token after the platform stack is deployed, so the
 * token never appears in a CloudFormation template.
 */
export class KiroSideStack extends Stack {
  constructor(scope: Construct, id: string, props: KiroSideStackProps) {
    super(scope, id, props);

    const kiro = new iam.ServicePrincipal('q.amazonaws.com');

    const key = new kms.Key(this, 'OtelExportKey', {
      alias: `alias/${NAMES.project}-otel-export`,
      description: 'Kiro Insights PoC: encrypts the Kiro OpenTelemetry export secrets',
      enableKeyRotation: true,
      removalPolicy: RemovalPolicy.DESTROY,
      pendingWindow: Duration.days(7),
    });
    key.addToResourcePolicy(new iam.PolicyStatement({
      sid: 'AllowKiroDecryptViaSecretsManager',
      principals: [kiro],
      actions: ['kms:Decrypt', 'kms:DescribeKey'],
      resources: ['*'],
      conditions: { StringEquals: { 'kms:ViaService': `secretsmanager.${this.region}.amazonaws.com` } },
    }));

    const placeholder = SecretValue.unsafePlainText(JSON.stringify({
      OTEL_EXPORTER_OTLP_ENDPOINT: 'https://placeholder.invalid',
      OTEL_EXPORTER_OTLP_HEADERS: 'Authorization=Bearer placeholder-run-sync-kiro-secrets',
    }));

    const mk = (cid: string, name: string, description: string) => {
      const s = new secretsmanager.Secret(this, cid, {
        secretName: name,
        description,
        encryptionKey: key,
        secretStringValue: placeholder,
        removalPolicy: RemovalPolicy.DESTROY,
      });
      s.addToResourcePolicy(new iam.PolicyStatement({
        sid: 'AllowKiroGetSecretValue',
        principals: [kiro],
        actions: ['secretsmanager:GetSecretValue'],
        resources: ['*'],
      }));
      return s;
    };
    const metrics = mk('MetricsSecret', NAMES.metricsSecretName, 'Kiro OpenTelemetry daily metrics export: collector endpoint and bearer token');
    const events = mk('EventsSecret', NAMES.eventsSecretName, 'Kiro OpenTelemetry real-time events export: collector endpoint and bearer token');

    new CfnOutput(this, 'MetricsSecretArn', { value: metrics.secretArn, description: 'Kiro console > OpenTelemetry metrics > credentials' });
    new CfnOutput(this, 'EventsSecretArn', { value: events.secretArn, description: 'Kiro console > OpenTelemetry real-time events > credentials' });
    new CfnOutput(this, 'KmsKeyArn', { value: key.keyArn });

    if (!props.config.csvBackfill) return;

    // ------------------------------------------------------------------ CSV report bucket (Kiro writes here)
    // Kiro requires a bucket in the profile's account and Region, with a prefix. SSE-S3 encryption.
    const csvBucket = new s3.Bucket(this, 'CsvReports', {
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      enforceSSL: true,
      lifecycleRules: [{ expiration: Duration.days(400) }],
      removalPolicy: RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
    });
    csvBucket.addToResourcePolicy(new iam.PolicyStatement({
      sid: 'KiroLogsWrite',
      principals: [kiro],
      actions: ['s3:PutObject'],
      resources: [csvBucket.arnForObjects(`${CSV_PREFIX}*`)],
      conditions: {
        StringEquals: { 'aws:SourceAccount': this.account },
        ArnLike: { 'aws:SourceArn': `arn:${this.partition}:codewhisperer:${this.region}:${this.account}:*` },
      },
    }));

    // ------------------------------------------------------------------ CSV -> OTLP bridge
    const bridgeLogs = new logs.LogGroup(this, 'CsvBridgeLogs', {
      logGroupName: `/${NAMES.project}/csv-bridge`,
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const bridge = new lambda.Function(this, 'CsvBridge', {
      functionName: `${NAMES.project}-csv-bridge`,
      description: 'Converts Kiro CSV user activity reports to OTLP daily metrics and posts them to the collector',
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: 'handler.handler',
      code: lambda.Code.fromAsset(path.join(ROOT, 'csv-bridge'), { exclude: ['__pycache__', '*.pyc'] }),
      timeout: Duration.minutes(5),
      memorySize: 512,
      reservedConcurrentExecutions: 2,
      logGroup: bridgeLogs,
      environment: {
        METRICS_SECRET_ARN: metrics.secretArn,
        CSV_PREFIX,
        CSV_BUCKET: csvBucket.bucketName,
      },
    });
    metrics.grantRead(bridge);
    csvBucket.grantRead(bridge);
    csvBucket.addEventNotification(s3.EventType.OBJECT_CREATED, new s3n.LambdaDestination(bridge),
      { prefix: `${CSV_PREFIX}AWSLogs/`, suffix: '.csv' });

    new CfnOutput(this, 'CsvBucketName', { value: csvBucket.bucketName });
    new CfnOutput(this, 'CsvDestinationUri', { value: `s3://${csvBucket.bucketName}/${CSV_PREFIX}`, description: 'Kiro console > CSV report > CSV destination' });
    new CfnOutput(this, 'CsvBridgeFunctionName', { value: bridge.functionName });
  }
}
