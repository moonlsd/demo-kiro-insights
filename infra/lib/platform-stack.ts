import * as fs from 'fs';
import * as path from 'path';
import { CfnOutput, Duration, Fn, RemovalPolicy, Stack, StackProps } from 'aws-cdk-lib';
import * as cloudfront from 'aws-cdk-lib/aws-cloudfront';
import * as origins from 'aws-cdk-lib/aws-cloudfront-origins';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as opensearch from 'aws-cdk-lib/aws-opensearchservice';
import * as osis from 'aws-cdk-lib/aws-osis';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as subs from 'aws-cdk-lib/aws-sns-subscriptions';
import * as cr from 'aws-cdk-lib/custom-resources';
import { Construct } from 'constructs';
import { KiroInsightsConfig, NAMES } from './config';

export interface PlatformStackProps extends StackProps {
  readonly config: KiroInsightsConfig;
}

const ROOT = path.join(__dirname, '..', '..');

/**
 * Kiro (us-east-1) --HTTPS/OTLP--> CloudFront --VPC origin--> internal ALB --> ECS Fargate collector
 *   --SigV4--> OpenSearch Ingestion --> OpenSearch domain (+ raw archive and DLQ in S3)
 */
export class PlatformStack extends Stack {
  constructor(scope: Construct, id: string, props: PlatformStackProps) {
    super(scope, id, props);
    const cfg = props.config;

    // ------------------------------------------------------------------ network
    // Public subnets: collector tasks (public IP for outbound only, no inbound from the internet).
    // Private isolated subnets: internal ALB, reached only through the CloudFront VPC origin.
    const vpc = new ec2.Vpc(this, 'Vpc', {
      maxAzs: 2,
      natGateways: 0,
      subnetConfiguration: [
        { name: 'public', subnetType: ec2.SubnetType.PUBLIC, cidrMask: 24 },
        { name: 'private', subnetType: ec2.SubnetType.PRIVATE_ISOLATED, cidrMask: 24 },
      ],
    });

    // VPC Block Public Access, when on in this Region, blocks the internet gateway for this VPC. CloudFront VPC
    // origins and the collector's outbound calls (image pull, Secrets Manager, OpenSearch Ingestion) both need it.
    // The exclusion applies to this VPC only; the account-level setting is unchanged.
    let bpaExclusion: ec2.CfnVPCBlockPublicAccessExclusion | undefined;
    if (cfg.vpcBpaExclusion) {
      bpaExclusion = new ec2.CfnVPCBlockPublicAccessExclusion(this, 'BpaExclusion', {
        vpcId: vpc.vpcId,
        internetGatewayExclusionMode: 'allow-bidirectional',
      });
    }

    // ------------------------------------------------------------------ storage: raw archive + DLQ
    const archive = new s3.Bucket(this, 'Archive', {
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      enforceSSL: true,
      lifecycleRules: [{ expiration: Duration.days(cfg.archiveRetentionDays) }],
      removalPolicy: RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
    });

    // ------------------------------------------------------------------ secrets
    const pw = (username: string) => ({
      secretStringTemplate: JSON.stringify({ username }),
      generateStringKey: 'password',
      passwordLength: 24,
      requireEachIncludedType: true,
      excludeCharacters: `"'\\/@:\`{}$ `,
    });
    const adminSecret = new secretsmanager.Secret(this, 'OpenSearchAdmin', {
      secretName: `${NAMES.project}/opensearch-admin`,
      description: 'OpenSearch master user (internal user database)',
      generateSecretString: pw('admin'),
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const viewerSecret = new secretsmanager.Secret(this, 'OpenSearchViewer', {
      secretName: `${NAMES.project}/opensearch-viewer`,
      description: 'Read-only Dashboards user',
      generateSecretString: pw('kiro-viewer'),
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const token = (cid: string, name: string, description: string) => new secretsmanager.Secret(this, cid, {
      secretName: name,
      description,
      // Alphanumeric only: Kiro splits headers on "," and the first "=".
      generateSecretString: { passwordLength: 48, excludePunctuation: true, includeSpace: false },
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const tokenMetrics = token('TokenMetrics', `${NAMES.project}/collector-token-metrics`, 'Bearer token Kiro uses for the daily metrics export');
    const tokenEvents = token('TokenEvents', `${NAMES.project}/collector-token-events`, 'Bearer token Kiro uses for the real-time events export');

    // ------------------------------------------------------------------ OpenSearch domain
    const domainArn = `arn:${this.partition}:es:${this.region}:${this.account}:domain/${NAMES.domainName}`;

    const pipelineRole = new iam.Role(this, 'PipelineRole', {
      roleName: `${NAMES.project}-osis-pipeline-${this.region}`,
      description: 'OpenSearch Ingestion pipeline role: write to the domain and the archive bucket',
      assumedBy: new iam.ServicePrincipal('osis-pipelines.amazonaws.com', {
        conditions: { StringEquals: { 'aws:SourceAccount': this.account } },
      }),
    });
    pipelineRole.addToPolicy(new iam.PolicyStatement({ actions: ['es:DescribeDomain'], resources: [domainArn] }));
    pipelineRole.addToPolicy(new iam.PolicyStatement({ actions: ['es:ESHttp*'], resources: [`${domainArn}/*`] }));
    archive.grantPut(pipelineRole);

    const publicAccess = new iam.PolicyStatement({
      sid: 'FineGrainedAccessControlDecides',
      principals: [new iam.AnyPrincipal()],
      actions: ['es:ESHttp*'],
      resources: [`${domainArn}/*`],
      conditions: cfg.allowedCidrs.length ? { IpAddress: { 'aws:SourceIp': cfg.allowedCidrs } } : undefined,
    });
    const pipelineAccess = new iam.PolicyStatement({
      sid: 'IngestionPipeline',
      principals: [new iam.ArnPrincipal(pipelineRole.roleArn)],
      actions: ['es:ESHttp*', 'es:DescribeDomain'],
      resources: [domainArn, `${domainArn}/*`],
    });

    const multiNode = cfg.opensearchDataNodes > 1;
    const domain = new opensearch.Domain(this, 'Domain', {
      domainName: NAMES.domainName,
      version: opensearch.EngineVersion.openSearch(cfg.opensearchVersion),
      capacity: {
        dataNodes: cfg.opensearchDataNodes,
        dataNodeInstanceType: cfg.opensearchInstanceType,
        multiAzWithStandbyEnabled: false,
      },
      ebs: { volumeSize: cfg.opensearchVolumeGb, volumeType: ec2.EbsDeviceVolumeType.GP3 },
      zoneAwareness: multiNode ? { enabled: true, availabilityZoneCount: 2 } : undefined,
      nodeToNodeEncryption: true,
      encryptionAtRest: { enabled: true },
      enforceHttps: true,
      tlsSecurityPolicy: opensearch.TLSSecurityPolicy.TLS_1_2,
      fineGrainedAccessControl: {
        masterUserName: 'admin',
        masterUserPassword: adminSecret.secretValueFromJson('password'),
      },
      accessPolicies: [publicAccess, pipelineAccess],
      removalPolicy: RemovalPolicy.DESTROY,
    });

    // ------------------------------------------------------------------ OpenSearch Ingestion pipeline
    const pipelineLogs = new logs.LogGroup(this, 'PipelineLogs', {
      logGroupName: `/aws/vendedlogs/OpenSearchIngestion/${NAMES.pipelineName}/audit-logs`,
      retention: logs.RetentionDays.ONE_WEEK,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const pipelineBody = fs.readFileSync(path.join(ROOT, 'pipeline', 'kiro-insights-pipeline.yaml'), 'utf8')
      .split('\n').filter((l) => !l.trimStart().startsWith('#')).join('\n')
      .split('{{REGION}}').join(this.region)
      .split('{{DOMAIN_ENDPOINT}}').join(`https://${domain.domainEndpoint}`)
      .split('{{PIPELINE_ROLE_ARN}}').join(pipelineRole.roleArn)
      .split('{{ARCHIVE_BUCKET}}').join(archive.bucketName);

    const pipeline = new osis.CfnPipeline(this, 'Pipeline', {
      pipelineName: NAMES.pipelineName,
      minUnits: cfg.osiMinUnits,
      maxUnits: cfg.osiMaxUnits,
      pipelineConfigurationBody: pipelineBody,
      pipelineRoleArn: pipelineRole.roleArn,
      bufferOptions: { persistentBufferEnabled: false },
      logPublishingOptions: { isLoggingEnabled: true, cloudWatchLogDestination: { logGroup: pipelineLogs.logGroupName } },
    });
    pipeline.node.addDependency(domain, pipelineRole);

    // ------------------------------------------------------------------ collector on ECS Fargate
    const cluster = new ecs.Cluster(this, 'Cluster', { vpc, containerInsightsV2: ecs.ContainerInsights.DISABLED });

    const collectorLogs = new logs.LogGroup(this, 'CollectorLogs', {
      logGroupName: `/${NAMES.project}/collector`,
      retention: logs.RetentionDays.ONE_WEEK,
      removalPolicy: RemovalPolicy.DESTROY,
    });

    const taskDef = new ecs.FargateTaskDefinition(this, 'CollectorTask', {
      cpu: 512,
      memoryLimitMiB: 1024,
      runtimePlatform: { cpuArchitecture: ecs.CpuArchitecture.ARM64, operatingSystemFamily: ecs.OperatingSystemFamily.LINUX },
    });
    taskDef.addToTaskRolePolicy(new iam.PolicyStatement({ actions: ['osis:Ingest'], resources: [pipeline.attrPipelineArn] }));

    const collectorConfig = fs.readFileSync(path.join(ROOT, 'collector', 'collector.yaml'), 'utf8');
    taskDef.addContainer('otelcol', {
      containerName: 'otelcol',
      image: ecs.ContainerImage.fromRegistry(cfg.collectorImage),
      command: ['--config=env:OTELCOL_CONFIG'],
      environment: {
        OTELCOL_CONFIG: collectorConfig,
        OSIS_ENDPOINT: `https://${Fn.select(0, pipeline.attrIngestEndpointUrls)}`,
        OSIS_PIPELINE_PATH: `/${NAMES.pipelineName}`,
        AWS_REGION: this.region,
      },
      secrets: {
        KIRO_TOKEN_METRICS: ecs.Secret.fromSecretsManager(tokenMetrics),
        KIRO_TOKEN_EVENTS: ecs.Secret.fromSecretsManager(tokenEvents),
      },
      portMappings: [{ containerPort: 4318 }, { containerPort: 13133 }],
      logging: ecs.LogDrivers.awsLogs({ streamPrefix: 'otelcol', logGroup: collectorLogs }),
    });

    // Note: cdk synth warns about "${env:...}" in this environment variable (E1029). That text is for the
    // collector, which resolves it at startup; CloudFormation passes it through unchanged.
    const albSg = new ec2.SecurityGroup(this, 'AlbSg', { vpc, description: 'Internal ALB: HTTP from CloudFront only', allowAllOutbound: true });
    const taskSg = new ec2.SecurityGroup(this, 'CollectorSg', { vpc, description: 'Collector tasks: OTLP and health check from the ALB only', allowAllOutbound: true });
    taskSg.addIngressRule(albSg, ec2.Port.tcp(4318), 'OTLP/HTTP from ALB');
    taskSg.addIngressRule(albSg, ec2.Port.tcp(13133), 'Health check from ALB');

    const service = new ecs.FargateService(this, 'CollectorService', {
      cluster,
      taskDefinition: taskDef,
      desiredCount: cfg.collectorDesiredCount,
      assignPublicIp: true, // outbound to ghcr.io, Secrets Manager and OpenSearch Ingestion without a NAT gateway
      vpcSubnets: { subnetType: ec2.SubnetType.PUBLIC },
      securityGroups: [taskSg],
      minHealthyPercent: 100,
      maxHealthyPercent: 200,
      circuitBreaker: { rollback: true },
    });

    if (bpaExclusion) service.node.addDependency(bpaExclusion);

    // ------------------------------------------------------------------ internal ALB
    const alb = new elbv2.ApplicationLoadBalancer(this, 'Alb', {
      vpc,
      internetFacing: false,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_ISOLATED },
      securityGroup: albSg,
    });
    const listener = alb.addListener('Http', {
      port: 80,
      protocol: elbv2.ApplicationProtocol.HTTP,
      open: false,
      defaultAction: elbv2.ListenerAction.fixedResponse(404, { contentType: 'text/plain', messageBody: 'not found' }),
    });
    const targetGroup = new elbv2.ApplicationTargetGroup(this, 'CollectorTg', {
      vpc,
      port: 4318,
      protocol: elbv2.ApplicationProtocol.HTTP,
      targetType: elbv2.TargetType.IP,
      targets: [service.loadBalancerTarget({ containerName: 'otelcol', containerPort: 4318 })],
      healthCheck: { port: '13133', path: '/', healthyHttpCodes: '200', interval: Duration.seconds(15) },
      deregistrationDelay: Duration.seconds(30),
    });
    listener.addAction('Otlp', {
      priority: 10,
      conditions: [
        elbv2.ListenerCondition.pathPatterns(['/v1/metrics', '/v1/logs']),
        elbv2.ListenerCondition.httpRequestMethods(['POST']),
      ],
      action: elbv2.ListenerAction.forward([targetGroup]),
    });

    // Allow the ALB only from CloudFront's origin-facing addresses (looked up at deploy time).
    const prefixList = new cr.AwsCustomResource(this, 'CloudFrontPrefixList', {
      onUpdate: {
        service: 'EC2',
        action: 'describeManagedPrefixLists',
        parameters: { Filters: [{ Name: 'prefix-list-name', Values: ['com.amazonaws.global.cloudfront.origin-facing'] }] },
        physicalResourceId: cr.PhysicalResourceId.of('cloudfront-origin-facing-prefix-list'),
        outputPaths: ['PrefixLists.0.PrefixListId'],
      },
      policy: cr.AwsCustomResourcePolicy.fromSdkCalls({ resources: cr.AwsCustomResourcePolicy.ANY_RESOURCE }),
      installLatestAwsSdk: false,
    });
    new ec2.CfnSecurityGroupIngress(this, 'AlbFromCloudFront', {
      groupId: albSg.securityGroupId,
      ipProtocol: 'tcp',
      fromPort: 80,
      toPort: 80,
      sourcePrefixListId: prefixList.getResponseField('PrefixLists.0.PrefixListId'),
      description: 'CloudFront origin-facing (VPC origin)',
    });

    // ------------------------------------------------------------------ CloudFront: public HTTPS endpoint for Kiro
    // *.cloudfront.net has a publicly trusted certificate, which Kiro requires. No custom domain is needed.
    // Edge token check: a CloudFront Function compares the SHA-256 of the bearer token with the digests in a
    // key value store, so requests without a valid Kiro token are rejected before they reach the origin.
    let edgeAssociations: cloudfront.FunctionAssociation[] | undefined;
    let tokenStore: cloudfront.KeyValueStore | undefined;
    if (cfg.edgeTokenCheck) {
      tokenStore = new cloudfront.KeyValueStore(this, 'EdgeTokens', {
        keyValueStoreName: `${NAMES.project}-tokens-${this.region}`,
        comment: 'SHA-256 digests of the Kiro export bearer tokens',
      });
      const edgeAuth = new cloudfront.Function(this, 'EdgeAuth', {
        functionName: `${NAMES.project}-edge-auth-${this.region}`,
        comment: 'Allow only POST /v1/metrics|/v1/logs with a valid Kiro bearer token',
        runtime: cloudfront.FunctionRuntime.JS_2_0,
        code: cloudfront.FunctionCode.fromFile({ filePath: path.join(ROOT, 'edge', 'edge-auth.js') }),
        keyValueStore: tokenStore,
      });
      edgeAssociations = [{ function: edgeAuth, eventType: cloudfront.FunctionEventType.VIEWER_REQUEST }];
    }

    const distribution = new cloudfront.Distribution(this, 'Edge', {
      comment: 'Kiro Insights PoC - OTLP endpoint for Kiro OpenTelemetry exports',
      defaultBehavior: {
        origin: origins.VpcOrigin.withApplicationLoadBalancer(alb, {
          vpcOriginName: `${NAMES.project}-collector`,
          protocolPolicy: cloudfront.OriginProtocolPolicy.HTTP_ONLY,
          httpPort: 80,
          readTimeout: Duration.seconds(60),
        }),
        allowedMethods: cloudfront.AllowedMethods.ALLOW_ALL,
        cachePolicy: cloudfront.CachePolicy.CACHING_DISABLED,
        originRequestPolicy: cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.HTTPS_ONLY,
        compress: false,
        functionAssociations: edgeAssociations,
      },
      priceClass: cloudfront.PriceClass.PRICE_CLASS_100,
      httpVersion: cloudfront.HttpVersion.HTTP2,
    });

    if (bpaExclusion) distribution.node.addDependency(bpaExclusion);

    // ------------------------------------------------------------------ alerts
    const topic = new sns.Topic(this, 'Alerts', { topicName: `${NAMES.project}-alerts` });
    if (cfg.alertEmail) topic.addSubscription(new subs.EmailSubscription(cfg.alertEmail));
    const alertsRole = new iam.Role(this, 'AlertsPublishRole', {
      roleName: `${NAMES.project}-opensearch-sns-${this.region}`,
      description: 'Lets OpenSearch Alerting publish to the Kiro Insights SNS topic',
      assumedBy: new iam.ServicePrincipal('es.amazonaws.com'),
    });
    topic.grantPublish(alertsRole);

    // ------------------------------------------------------------------ outputs (read by scripts/kiro_poc.py)
    const out = (cid: string, value: string, description?: string) => new CfnOutput(this, cid, { value, description });
    out('OtlpEndpoint', `https://${distribution.distributionDomainName}`, 'OTEL_EXPORTER_OTLP_ENDPOINT for both Kiro secrets');
    out('DashboardsUrl', `https://${domain.domainEndpoint}/_dashboards`);
    out('DomainEndpoint', domain.domainEndpoint);
    out('AdminSecretArn', adminSecret.secretArn);
    out('ViewerSecretArn', viewerSecret.secretArn);
    out('TokenMetricsSecretArn', tokenMetrics.secretArn);
    out('TokenEventsSecretArn', tokenEvents.secretArn);
    out('PipelineRoleArn', pipelineRole.roleArn);
    out('PipelineName', NAMES.pipelineName);
    out('PipelineLogGroup', pipelineLogs.logGroupName);
    out('CollectorLogGroup', collectorLogs.logGroupName);
    out('ClusterName', cluster.clusterName);
    out('ServiceName', service.serviceName);
    out('ArchiveBucket', archive.bucketName);
    out('AlertsTopicArn', topic.topicArn);
    out('AlertsRoleArn', alertsRole.roleArn);
    if (tokenStore) out('EdgeTokenStoreArn', tokenStore.keyValueStoreArn, 'Key value store with the token digests (sync-kiro-secrets fills it)');
  }
}
