/** One picture of a character version (api/cast_routes.py _image_out). */
export interface CastImage {
  image_id: string;
  character_id: string;
  version: number;
  role: string;
  status: string;
  sha256: string;
  ext: string;
  mime: string;
  width: number;
  height: number;
  bytes: number;
  is_primary: boolean;
  placeholder: boolean;
  source: string | null;
  job_id: string | null;
  original_filename: string | null;
  created_by: string | null;
  created_at: string;
  url: string;
  thumb_url: string;
  /** A plain note for an upload the studio sharpens up for the models (short side under 512 px). */
  size_note?: string | null;
}

export interface SheetJob {
  job_id: string;
  version: number;
  stage: string;
  view: string;
  attempt: number;
  workflow_id: string | null;
  status: string;
  error: string | null;
  image_id: string | null;
  estimated_usd_micros: number | null;
  created_at: string;
}

export interface CastVersion {
  version: number;
  label: string;
  outfit: string;
  derived_from_version: number | null;
  locked: boolean;
  locked_at: string | null;
  lock_hash: string | null;
  sheet_stage: string;
  clause: string;
  images: CastImage[];
  sheet_jobs: SheetJob[];
  /** An admin's rewrites of the locked words, oldest first (api/cast_routes.py revise-lock). */
  lock_revisions?: LockRevision[];
  /** An admin reopened the sheet pictures of this locked look (api/cast_routes.py reopen-sheets). */
  sheet_reopen?: boolean;
  sheet_reopen_at?: string | null;
  sheet_reopen_by?: string | null;
  sheet_reopen_images?: string[];
  /** While reopened: the archived sheet the lock still covers and shots still use. */
  archived_images?: CastImage[];
}

export interface LockRevision {
  at: string;
  by: string | null;
  version: number;
  reason: string;
  before: { locked_description: string; outfit: string; lock_hash: string };
  after: { locked_description: string; outfit: string; lock_hash: string };
}

export interface CastCharacter {
  character_id: string;
  slug: string;
  name: string;
  role: string;
  description: string;
  body_type?: string; // a built-in body type (BODY_TYPES) or a body preset of the show; humanoid when missing
  sheet_pose?: string; // the character's own pose in its sheet pictures ('' = its body type's)
  library_kind: string;
  library_id: string;
  default_version: number;
  versions: CastVersion[];
  /** 'place' or 'outfit' for a reference entry of the cast library (CastView places and outfits). */
  kind?: ReferenceKind | 'character';
  /** An outfit linked to a character is worn only by them (character_id; null = anyone). */
  wearer_id?: string | null;
}

export type ReferenceKind = 'place' | 'outfit';

/** One view of a place's or outfit's sheet, from the episode's show (the main view first). */
export interface ReferenceSheetView {
  id: string;
  role: string;
  label: string;
  main: boolean;
}

export interface CastShot {
  shot_id: string;
  prompt: string | null; // null for a member who may not see this episode's prompts (prompts_hidden)
  characters: string[];
  cast: CastPick[];
  allow_text: boolean | null;
  text_policy: string | null;
  refs: { key: string; label: string }[];
  notes: string[];
}

export interface CastPick {
  character: string;
  version: number | null;
  /** The outfit the character wears in the shot (an outfit's id), and which of its versions. */
  outfit?: string;
  outfit_version?: number;
}

export type CastEntryOut = string | { character: string; version?: number; outfit?: string; outfit_version?: number };

export interface SheetEstimate {
  stage: string;
  mode: string;
  model_path: string;
  count: number;
  views: string[];
  per_image_usd_micros: number[];
  total_usd_micros: number;
  resolution: string | null;
  dry_run: boolean;
  summary: string;
}

export interface SeriesInfo {
  series_id: string;
  name: string;
  owner_user_id: string | null;
  episodes?: string[];
  episode_count?: number;
  can_edit?: boolean;
}

/** GET /api/episodes/{id}/cast. */
export interface CastView {
  episode_id: string;
  library: { kind: 'episode' | 'series'; id: string };
  series: SeriesInfo | null;
  characters: CastCharacter[];
  places?: CastCharacter[];
  outfits?: CastCharacter[];
  shots: {
    uploaded: boolean;
    shots: CastShot[];
    plan: { errors: string[]; notes: string[]; text_policy: string | null } | null;
    error: string | null;
  };
  prompts_hidden: boolean;
  still_max_refs: number | null;
  sheet: {
    dry_run: boolean;
    live_mode: boolean;
    model_path: string | null;
    model_error: string | null;
    text_options: [number, number];
    reference_options: [number, number];
    /** The episode's show's place and outfit sheets (absent when its show profile cannot be read). */
    reference_sheets?: Partial<Record<ReferenceKind, { lead: string; views: ReferenceSheetView[] }>>;
    reference_sheets_error?: string | null;
  };
  limits: {
    max_upload_bytes: number;
    min_image_px: number;
    small_image_px?: number;
    sharpen_below_px?: number;
    formats: string[];
    max_uploads_per_version: number;
    max_characters: number;
    max_cast_per_shot: number;
    max_references_per_kind?: number;
  };
  can_edit: boolean;
  /** Admins may rewrite the words of a locked look and replace its sheet pictures, also during a run. */
  can_revise_locks?: boolean;
}

export interface RightsAnswers {
  rights: '' | 'original' | 'owned';
  realPerson: boolean;
  likenessConsent: boolean;
}

/** A drafted character in the create wizard (draft-from-idea's `cast`). */
export interface DraftCastEntry {
  code: string;
  slug: string;
  name: string;
  role?: string;
  description?: string;
  shots?: string[];
}

export interface DraftCastRow {
  code: string;
  slug: string;
  name: string;
  role: string;
  description: string;
  shots: string[];
  seriesSlug: string;
}

export interface ImportedCharacter {
  code: string | null;
  slug: string;
  character_id: string;
  name: string;
  default_version: number;
  status: 'created' | 'existing';
}

export type SheetStep = 'start' | 'working' | 'pick' | 'turnaround' | 'approve' | 'relock' | 'locked';

export declare const PICTURE_TYPES: string[];
export declare const PICTURE_ACCEPT: string;
export declare const MAX_CAST_PER_SHOT: number;
export declare const PICTURE_LABELS: Record<string, string>;
export declare const SHEET_ORDER: string[];
export declare const SHEET_STEP_TEXT: Record<SheetStep, string>;
export declare const REOPENED_TEXT: string;

export declare function pictureProblem(
  file: { name?: string; type?: string; size?: number } | null | undefined,
  maxBytes?: number | null,
): string | null;

/** The picture size limits every upload form gets (hfvg/cast_store.py size_limits). */
export interface PictureSizeLimits {
  max_upload_bytes?: number;
  min_image_px: number;
  small_image_px?: number;
  sharpen_below_px?: number;
}
export declare const SMALL_PICTURE_NOTE: string;
export declare const VERY_SMALL_PICTURE_NOTE: string;
export declare function pictureSizeCheck(
  width: number | null | undefined,
  height: number | null | undefined,
  limits: PictureSizeLimits | null | undefined,
): { problem: string | null; note: string | null };
export declare function pictureHint(limits: PictureSizeLimits | null | undefined): string;
export declare function emptyRights(): RightsAnswers;
export declare function rightsProblem(answers: RightsAnswers | null | undefined): string | null;
export declare function rightsFields(answers: RightsAnswers): [string, string][];
export declare function addForm(
  view: Pick<CastView, 'can_edit' | 'characters' | 'limits'> | null | undefined,
): { shown: boolean; first: boolean; title: string };
export declare function addWithPhotoProblem(
  name: string | null | undefined,
  file: { name?: string; type?: string; size?: number } | null | undefined,
  answers: RightsAnswers | null | undefined,
  maxBytes?: number | null,
): string | null;
export declare function withPictureFields(
  fields: { name?: string; role?: string; description?: string; body_type?: string; sheet_pose?: string }
    | null | undefined,
  answers: RightsAnswers,
): [string, string][];
export interface BodyChoice {
  value: string;
  label: string;
}
export declare const BODY_TYPES: BodyChoice[];
export declare function bodyPresetsUrl(episodeId: string | null | undefined): string;
export declare function bodyChoices(
  answer: { body_types?: { value?: unknown; label?: unknown; source?: unknown }[] } | null | undefined,
): BodyChoice[];
export declare function loadBodyPresets(
  episodeId: string | null | undefined,
  fetchJson: (path: string) => Promise<unknown>,
): Promise<BodyChoice[]>;
export declare function bodyFields(
  fields: { body_type?: string; sheet_pose?: string } | null | undefined,
): [string, string][];
export declare function bodyNote(
  character: Pick<CastCharacter, 'body_type' | 'sheet_pose'> | null | undefined,
  choices?: BodyChoice[],
): string | null;
export declare function versionPictures(version: CastVersion | null | undefined, roles?: string[]): {
  uploads: CastImage[];
  options: CastImage[];
  sheet: CastImage[];
  archived: CastImage[];
};
export declare function sheetInUse(version: CastVersion | null | undefined, roles?: string[]): CastImage[];
export declare function activeJobs(version: CastVersion | null | undefined): SheetJob[];
export declare function anyActiveJobs(characters: CastCharacter[] | null | undefined): boolean;
export declare function latestRequest(version: CastVersion | null | undefined): SheetJob[];
export declare function jobStatusText(status: string): string;
export declare function requestProblems(version: CastVersion | null | undefined, labels?: Record<string, string>): string[];
export declare function sheetStep(version: CastVersion | null | undefined): SheetStep;
export declare function optionCounts(fromPicture: boolean): number[];
export declare function defaultOptionCount(fromPicture: boolean): number;
export declare function estimateText(estimate: Pick<SheetEstimate, 'count' | 'dry_run' | 'total_usd_micros'>): string;
export declare function estimateWhat(estimate: Pick<SheetEstimate, 'count'>): string;
export declare function sheetHasPlaceholders(version: CastVersion | null | undefined, roles?: string[]): boolean;
export declare function sheetAdminBody(
  action: 'reopen' | 'relock' | 'cancel',
  reason: string,
  version: CastVersion | null | undefined,
  dryRun: boolean,
  roles?: string[],
): { reason: string; allow_placeholder?: boolean };
export declare function lockedDescription(
  character: Pick<CastCharacter, 'name' | 'description' | 'kind'>,
  version: Pick<CastVersion, 'clause' | 'outfit'>,
): string;

/** The words and pictures of a sheet's steps; "{name}" and "{v}" are filled in by fillWords. */
export interface SheetWords {
  title: string;
  roles: string[];
  labels: Record<string, string>;
  steps: Record<SheetStep, string>;
  options: string;
  pick: string;
  pickQuestion: string;
  picked: string;
  fromPicture: string;
  derived: string;
  checkFurther: string;
  makeFurther: string;
  redoFurther: string;
  redoQuestion: string;
  redoNewQuestion: string;
  startOverQuestion: string;
  approve: string;
  approveQuestion: string;
  approved: string;
  blocked: string;
}
export interface ReferenceText {
  one: string;
  intro: string;
  empty: string;
  add: string;
  namePlaceholder: string;
  describe: string;
  photoHint: string;
  sheet: string;
  newVersion: string;
  newVersionHint: string;
  versionPlaceholder: string;
}
export type LibraryTab = 'characters' | 'places' | 'outfits';
export declare const LIBRARY_TABS: { id: LibraryTab; label: string }[];
export declare const REFERENCE_TEXT: Record<ReferenceKind, ReferenceText>;
export declare const CHARACTER_SHEET_WORDS: SheetWords;
export declare function sheetWords(kind: string | null | undefined, view: Pick<CastView, 'sheet'> | null | undefined): SheetWords;
export declare function fillWords(text: string, values?: { name?: string; v?: number | string }): string;
export declare function referencesOf(view: Pick<CastView, 'places' | 'outfits'> | null | undefined, kind: ReferenceKind): CastCharacter[];
export declare function referenceAddForm(
  view: Pick<CastView, 'can_edit' | 'places' | 'outfits' | 'limits'> | null | undefined,
  kind: ReferenceKind,
): { shown: boolean; title: string };
export declare function addReferenceProblem(
  kind: ReferenceKind,
  name: string | null | undefined,
  file: { name?: string; type?: string; size?: number } | null | undefined,
  answers: RightsAnswers | null | undefined,
  maxBytes?: number | null,
): string | null;
export declare function referencePictureFields(
  fields: { name?: string; description?: string; wearer_id?: string | null } | null | undefined,
  answers: RightsAnswers,
): [string, string][];
export declare function outfitChoices<T extends Pick<CastCharacter, 'wearer_id'>>(
  outfits: T[] | null | undefined,
  character: Pick<CastCharacter, 'character_id'> | null | undefined,
): T[];

export declare function castPicks(
  cast: (string | { character: string; version?: number | null; outfit?: string | null; outfit_version?: number | null })[]
    | null | undefined,
): CastPick[];
export declare function castEntries(picks: CastPick[]): CastEntryOut[];
export declare function toggleCast(picks: CastPick[], slug: string): CastPick[];
export declare function setCastVersion(picks: CastPick[], slug: string, version: number | null): CastPick[];
export declare function setCastOutfit(picks: CastPick[], slug: string, outfit: string | null): CastPick[];
export declare function samePicks(a: CastPick[] | null | undefined, b: CastPick[] | null | undefined): boolean;
export declare function shotCastChanges(
  shots: CastShot[],
  picks: Record<string, CastPick[]>,
  allowText: Record<string, boolean | null>,
): { shots: Record<string, CastEntryOut[]>; allow_text: Record<string, boolean | null> } | null;

export declare function draftCastRows(cast: DraftCastEntry[] | null | undefined): DraftCastRow[];
export declare function castRowsProblem(rows: DraftCastRow[]): string | null;
export declare function castImportBody(
  rows: DraftCastRow[],
  seriesCharacters?: Pick<CastCharacter, 'slug' | 'name' | 'role' | 'description'>[],
): { characters: { code: string; slug: string; name: string; role: string; description: string }[] };
export declare function shotsWithCast<T extends { shots: { id: string }[] }>(
  shotsJson: T,
  rows: DraftCastRow[],
  imported: Pick<ImportedCharacter, 'code' | 'slug'>[],
): T;
export declare function kitWithCast<T extends { characters?: Record<string, unknown> }>(
  kit: T,
  rows: DraftCastRow[],
  seriesCharacters?: Pick<CastCharacter, 'slug' | 'name' | 'role' | 'description'>[],
): T;
