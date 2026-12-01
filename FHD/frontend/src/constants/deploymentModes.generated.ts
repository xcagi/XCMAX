// CI SSOT: generated from config/deployment_modes.yaml — DO NOT EDIT BY HAND
// 改部署模式请编辑该 yaml 后运行: python scripts/dev/deployment_modes_ssot.py generate --apply

export type DeploymentModeId = 'absolute_safe' | 'safe' | 'performance';

export type DeploymentMode = {
  id: DeploymentModeId;
  level: number;
  label: string;
  badge: string;
  summary: string;
  networkScope: string;
  aiMode: 'online' | 'offline';
  databaseMode: 'independent';
  mobileConnection: string;
  performanceProfile: string;
  allowsOutbound: boolean;
  requiresPostgresql: boolean;
  features: string[];
};

export const DEFAULT_DEPLOYMENT_MODE: DeploymentModeId = 'safe';
export const DEPLOYMENT_MODE_IDS = [
  "absolute_safe",
  "safe",
  "performance"
] as const;
export const DEPLOYMENT_MODES = [
  {
    "id": "absolute_safe",
    "level": 1,
    "label": "本地模型预设",
    "badge": "局域网 · 本地模型",
    "summary": "选择本地模型与局域网连接偏好，数据库可独立配置。",
    "networkScope": "lan",
    "aiMode": "offline",
    "databaseMode": "independent",
    "mobileConnection": "lan_direct",
    "performanceProfile": "conservative",
    "allowsOutbound": false,
    "requiresPostgresql": false,
    "features": [
      "本地模型",
      "局域网连接",
      "独立存储选择"
    ]
  },
  {
    "id": "safe",
    "level": 2,
    "label": "在线模型预设",
    "badge": "公网 · 在线模型",
    "summary": "选择在线模型与公网连接偏好，数据库可独立配置。",
    "networkScope": "public",
    "aiMode": "online",
    "databaseMode": "independent",
    "mobileConnection": "public_relay_with_lan_fallback",
    "performanceProfile": "balanced",
    "allowsOutbound": true,
    "requiresPostgresql": false,
    "features": [
      "在线模型",
      "公网连接",
      "独立存储选择"
    ]
  },
  {
    "id": "performance",
    "level": 3,
    "label": "性能预设",
    "badge": "公网 · 性能配置",
    "summary": "选择在线模型与性能配置，数据库可独立配置。",
    "networkScope": "public",
    "aiMode": "online",
    "databaseMode": "independent",
    "mobileConnection": "public_relay_with_lan_fallback",
    "performanceProfile": "performance",
    "allowsOutbound": true,
    "requiresPostgresql": false,
    "features": [
      "在线模型",
      "性能配置",
      "独立存储选择"
    ]
  }
] as DeploymentMode[];
