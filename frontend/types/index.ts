export interface Profile {
  user_id: string
  email: string
  full_name: string | null
  avatar_url: string | null
  is_admin: boolean
  created_at: string
  updated_at: string
}

export interface UpdateProfileRequest {
  full_name?: string | null
  avatar_url?: string | null
}

export interface ErrorResponse {
  error: {
    code: string
    message: string
    request_id: string
  }
}

export interface Brand {
  id: string
  name: string
  logo_url: string | null
  kit_status: KitStatus
  created_at: string
  updated_at: string
}

export interface BrandListItem {
  id: string
  name: string
  logo_url: string | null
  kit_status: KitStatus
  created_at: string
}

export interface CreateBrandRequest {
  name: string
}

export interface UpdateBrandRequest {
  name: string
}

export interface LogoUploadResponse {
  logo_url: string
}

export interface AgentAccess {
  agent_access_enabled: boolean
}

export interface ProviderKey {
  id: string
  provider: 'openai' | 'gemini'
  label: string | null
  key_hint: string | null
  is_active: boolean
  is_valid: boolean | null
  last_validated_at: string | null
  last_validation_error: string | null
  created_at: string
}

export interface AddKeyRequest {
  provider: 'openai' | 'gemini'
  key: string
  label?: string | null
  make_active?: boolean
}

export interface ValidateKeyResponse {
  valid: boolean
  validated_at: string
  error: string | null
  key_id: string
}

export type ToneOption = 'formal' | 'casual' | 'playful' | 'professional' | 'friendly'
export type KitStatus = 'not_started' | 'in_progress' | 'complete'

export interface KitAnswers {
  tagline: string | null
  tone: ToneOption | null
  audience: string | null
  colors: string[]
  avoid_words: string | null
}

export interface BrandKit {
  brand_id: string
  brand_name: string
  answers: KitAnswers
  summary: string | null
  status: KitStatus
  completed_at: string | null
  updated_at: string | null
}

export interface UpsertKitRequest {
  answers: KitAnswers
}

export type Provider = 'openai' | 'gemini'
export type LogoMode = 'none' | 'prompt' | 'watermark' | 'both'
export type GenerationStatus = 'pending' | 'processing' | 'succeeded' | 'failed'

export type PlatformPreset =
  | 'instagram_post'
  | 'instagram_story'
  | 'instagram_reel_cover'
  | 'facebook_post'
  | 'facebook_cover'
  | 'facebook_story'
  | 'twitter_post'
  | 'twitter_header'
  | 'linkedin_post'
  | 'linkedin_banner'
  | 'tiktok_video_cover'
  | 'youtube_thumbnail'
  | 'youtube_banner'

export type BasedOnKind = 'reuse' | 'variation' | 'edit'

export interface GenerateRequest {
  /** For an Edit, the instruction; for a Variation, an optional note. */
  prompt?: string
  provider: Provider
  platform_preset: PlatformPreset
  logo_mode: LogoMode
  /** The earlier Generation of the same Brand this one is made from (ADR 0006). */
  based_on_generation_id?: string
  kind?: BasedOnKind
}

export interface GenerationResponse {
  id: string
  prompt: string
  provider: Provider
  model: string
  platform_preset: PlatformPreset
  width: number
  height: number
  logo_mode: LogoMode
  status: GenerationStatus
  image_url: string | null
  download_filename: string | null
  error_code: string | null
  error_message: string | null
  created_at: string
  completed_at: string | null
  /** Null once the Based-On Generation is deleted; the kind stays. */
  based_on_generation_id: string | null
  based_on_kind: BasedOnKind | null
  /** Whether a Variation or Edit can be based on it; otherwise only Reuse. */
  variation_and_edit_available: boolean
}

export type GenerationHistoryStatus = 'succeeded' | 'failed'

export interface GenerationHistoryItem {
  id: string
  prompt_excerpt: string
  provider: Provider
  model: string
  platform_preset: PlatformPreset
  width: number
  height: number
  logo_mode: LogoMode
  status: GenerationHistoryStatus
  /** Signed URL, valid for 24 hours. */
  image_url: string | null
  /** Signed URL of a small JPEG preview, when one exists. */
  preview_url: string | null
  error_message: string | null
  created_at: string
  completed_at: string | null
}

export interface GenerationHistoryPage {
  items: GenerationHistoryItem[]
  next_cursor: string | null
  page_size: 24
}

export interface GenerationDetail extends GenerationResponse {
  provider_request_id: string | null
}

export interface GenerationStatusBreakdown {
  pending: number
  processing: number
  succeeded: number
  failed: number
}

export interface GenerationProviderBreakdown {
  openai: number
  gemini: number
}

export interface AdminStats {
  total_accounts: number
  total_brands: number
  total_generations: number
  generations_by_status: GenerationStatusBreakdown
  generations_by_provider: GenerationProviderBreakdown
  generations_last_7d: number
  generations_last_30d: number
  brand_kits_complete: number
  active_provider_keys: number
  generations_by_source: Record<'web' | 'mcp' | 'api' | 'unknown', number>
  active_connections: number
  failed_agent_generations: number
  uncertain_outcomes: number
}

export interface AdminBrandListItem {
  id: string
  name: string
  owner_user_id: string
  owner_full_name: string | null
  kit_status: string
  generation_count: number
  has_active_key: boolean
  created_at: string
}

export interface AdminBrandsPage {
  items: AdminBrandListItem[]
  page: number
  per_page: number
  total: number
}

export type AgentConnection = {
  id: string
  revoked_at: string | null
  client_id: string
  client_name: string
  scopes: string[]
  first_used_at: string
  last_used_at: string
  spending_approved: boolean
}

export type ChargeConfirmation = {
  id: string
  state: 'pending' | 'approved' | 'declined' | 'expired' | 'consumed'
  brand_id: string
  brand_name: string | null
  from_agent: boolean
  client_name: string | null
  prompt: string | null
  provider: string | null
  platform_preset: string | null
  logo_mode: string | null
  created_at: string
  expires_at: string
  decided_at: string | null
}
