"""配置管理模块

优先级：命令行参数 > config.local.yaml > config.yaml > 内置默认值
"""

import os
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional

import yaml


@dataclass
class LLMConfig:
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    fallback_models: list = None  # 模型下线自动降级链
    # 模型时段调度：{enabled, daytime_model, night_model, ...}
    model_schedule: dict = None
    reasoning_effort: str = "high"
    temperature: float = 0.3
    max_tokens: int = 16384
    timeout: int = 240
    max_retries: int = 3
    # 单账号/多账号安全阀：两次请求开始的最小间隔（秒）与进程内最大并发请求数
    min_interval_seconds: float = 0.0
    max_concurrency: int = 0


@dataclass
class OutputConfig:
    dir: str = "output"
    copy_templates: bool = True
    deploy_cf_pages: bool = False


@dataclass
class ScheduleConfig:
    weekday: int = 5            # （旧字段，兼容保留）
    pick_time: str = "08:40"    # （旧字段，兼容保留）
    run_time: str = "09:00"     # 全量/增量开跑时间
    token_heal_time: str = "06:30"
    dedupe_days: int = 28       # （旧字段，兼容保留）
    full_day: int = 28          # 每月几号全量重估
    incr_day: int = 1           # 每月几号增量补池
    diff_time: str = "10:30"    # 每日 diff 固定池时间
    diff_retry_time: str = "20:30"  # 当天 diff 全军覆没时的晚间自动重试时间
    event_refresh: bool = True      # 事件重估：业绩预告/重大变更晚于估值日期自动重估
    event_refresh_max_daily: int = 30  # 事件重估单日上限（业绩预告季防雪崩，幂等次日续捡）

    def hhmm(self, key: str) -> tuple[int, int]:
        val = getattr(self, key)
        try:
            h, m = str(val).split(":")
            return (int(h), int(m))
        except Exception:
            return (9, 0)


@dataclass
class MethodRoutingConfig:
    enabled: bool = True
    llm_route: bool = True   # 2026-12-28：LLM 定性路由（行业+看点+底座），失败回退规则引擎


@dataclass
class BatchConfig:
    wave_size: int = 1
    max_retries: int = 1
    wave_interval: float = 10.0


@dataclass
class PipelineConfig:
    mode: str = "driver_tree"          # driver_tree（V3 兼容对照）/ feature_first（V4 四步侦查式无硬编码主路径，验收后切默认）/ legacy（旧 Playbook Recipe）
    red_team_enabled: bool = False     # 默认关闭：不自动为前 15% 标的加跑红队 LLM
    announcements_enabled: bool = True # 近 180 天公告直连（未配置端点时自动降级）


@dataclass
class DataConfig:
    timeout: int = 15
    cache: bool = True


@dataclass
class AppConfig:
    llm: LLMConfig = field(default_factory=LLMConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    batch: BatchConfig = field(default_factory=BatchConfig)
    data: DataConfig = field(default_factory=DataConfig)
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    method_routing: MethodRoutingConfig = field(default_factory=MethodRoutingConfig)
    pipeline: PipelineConfig = field(default_factory=PipelineConfig)
    # 外部催化事实（catalyst_notes）：{code: text} 或 {"_default": text}；由 --catalyst-file / 配置 / 环境变量注入
    catalyst_notes: Optional[dict] = None
    # 联网搜索补充（research 模型，所有个股；显式 catalyst_notes 优先）
    search_supplement: bool = False
    search_model: str = "research"
    project_root: Path = None

    def resolve_output_dir(self) -> Path:
        """返回输出目录的绝对路径（GUZHI_OUTPUT_DIR 环境变量优先，NAS 容器用）"""
        import os
        env = os.environ.get("GUZHI_OUTPUT_DIR", "").strip()
        if env:
            p = Path(env)
        else:
            p = Path(self.output.dir)
            if not p.is_absolute():
                p = self.project_root / p
        return p.resolve()

    def resolve_assets_dir(self) -> Path:
        """返回 assets 目录路径"""
        return (self.project_root / "assets").resolve()

    def resolve_data_dir(self) -> Path:
        """返回 data 输出目录路径"""
        return (self.resolve_output_dir() / "data").resolve()

    def resolve_runs_dir(self) -> Path:
        """返回 runs 目录路径"""
        return (self.resolve_output_dir() / "runs").resolve()


def load_config(project_root: Optional[Path] = None) -> AppConfig:
    """加载配置，config.local.yaml 优先于 config.yaml"""
    if project_root is None:
        project_root = Path(__file__).resolve().parent.parent

    config = AppConfig(project_root=project_root)

    # 加载 config.yaml
    config_path = project_root / "config.yaml"
    if config_path.exists():
        with open(config_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        _apply_dict(config, data)

    # config.local.yaml 覆盖
    local_path = project_root / "config.local.yaml"
    if local_path.exists():
        with open(local_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        _apply_dict(config, data)

    # 环境变量最终覆盖（NAS 容器注入）
    env_base = os.environ.get("GUZHI_LLM_BASE_URL", "").strip()
    if env_base:
        config.llm.base_url = env_base
    env_key = os.environ.get("GUZHI_LLM_API_KEY", "").strip()
    if env_key:
        config.llm.api_key = env_key
    env_model = os.environ.get("GUZHI_LLM_MODEL", "").strip()
    if env_model:
        config.llm.model = env_model
    env_fb = os.environ.get("GUZHI_LLM_FALLBACK_MODELS", "").strip()
    if env_fb:
        config.llm.fallback_models = [m.strip() for m in env_fb.split(",") if m.strip()]
    env_mi = os.environ.get("GUZHI_LLM_MIN_INTERVAL", "").strip()
    if env_mi:
        try:
            config.llm.min_interval_seconds = max(0.0, float(env_mi))
        except ValueError:
            pass
    env_mc = os.environ.get("GUZHI_LLM_MAX_CONCURRENCY", "").strip()
    if env_mc:
        try:
            config.llm.max_concurrency = max(0, int(env_mc))
        except ValueError:
            pass
    env_ss = os.environ.get("GUZHI_SEARCH_SUPPLEMENT", "").strip().lower()
    if env_ss in ("1", "true", "yes", "on"):
        config.search_supplement = True
    elif env_ss in ("0", "false", "no", "off"):
        config.search_supplement = False
    env_sm = os.environ.get("GUZHI_SEARCH_MODEL", "").strip()
    if env_sm:
        config.search_model = env_sm

    env_pm = os.environ.get("GUZHI_PIPELINE_MODE", "").strip()
    if env_pm in ("driver_tree", "legacy", "feature_first", "v4"):
        config.pipeline.mode = "feature_first" if env_pm == "v4" else env_pm

    return config


def _apply_dict(config: AppConfig, data: dict):
    """将字典数据应用到配置对象"""
    if "llm" in data:
        for k, v in data["llm"].items():
            if hasattr(config.llm, k):
                setattr(config.llm, k, v)
    if "output" in data:
        for k, v in data["output"].items():
            if hasattr(config.output, k):
                setattr(config.output, k, v)
    if "schedule" in data:
        for k, v in data["schedule"].items():
            if hasattr(config.schedule, k):
                setattr(config.schedule, k, v)
    if "method_routing" in data:
        for k, v in data["method_routing"].items():
            if hasattr(config.method_routing, k):
                setattr(config.method_routing, k, v)
    if "batch" in data:
        for k, v in data["batch"].items():
            if hasattr(config.batch, k):
                setattr(config.batch, k, v)
    if "pipeline" in data and isinstance(data["pipeline"], dict):
        for k, v in data["pipeline"].items():
            if hasattr(config.pipeline, k):
                setattr(config.pipeline, k, v)
    if "data" in data:
        for k, v in data["data"].items():
            if hasattr(config.data, k):
                setattr(config.data, k, v)
    if "catalyst_notes" in data and isinstance(data["catalyst_notes"], dict):
        config.catalyst_notes = {str(k): str(v) for k, v in data["catalyst_notes"].items()}
    if "search_supplement" in data:
        config.search_supplement = bool(data["search_supplement"])
    if data.get("search_model"):
        config.search_model = str(data["search_model"])
