export interface EpisodeLimit {
  value: string | number | null;
  source: 'episode' | 'server';
  server_default: string | number | null;
}
export interface EpisodeLineCap {
  value: string;
  usd_micros?: number;
  source: 'episode' | 'policy' | 'default';
  without_episode_setting?: string;
}
export interface EpisodeLimits {
  limits: Record<string, EpisodeLimit>;
  episode_stop_usd?: string;
  round_stop_usd?: string;
  line_caps_usd?: Record<string, EpisodeLineCap>;
  line_caps_total_usd?: string;
  episode_setting?: Record<string, unknown> | null;
}
export declare const DEFAULT_STOP_PERCENT: number;
export declare function formatLimit(name: string, value: string | number | null | undefined): string;
export declare function stopPercent(budget: { stop_percent?: number } | null | undefined): number;
export declare function episodeLimitsDisplay(limits: EpisodeLimits | null | undefined): {
  summary: string | null;
  own: string | null;
};
