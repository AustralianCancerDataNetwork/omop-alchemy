# Clinical analytics

Analytics packages combine domain-neutral retrieval with governed concept sets and clinical interpretation. This is where a procedure becomes evidence of radiotherapy, a series of measurements becomes a weight trajectory, or percentage weight loss becomes a severity grade.

## Oncology

| API | Capability |
|---|---|
| `OncologyEpisode` | Classifies episode purpose and modality; traverses events linked to the episode and its direct children. |
| `structural_modalities` / `concept_modalities` | Preserve every evidenced modality so mixed-treatment and SACT classification disagreements remain visible. |
| `structural_modality` / `concept_modality` | Select one deterministic modality in radiotherapy, surgery, diagnostic/staging, SACT priority order. |
| `OncologyProcedure` / `OncologyDrugExposure` | Add governed `is_radiotherapy`, `is_surgery`, `is_diagnostic_staging`, and `is_sact` questions to CDM facts. |
| `RTDoseSummary.from_procedures(...)` | Constructs one radiotherapy summary; `summarize_rt_procedures_by(...)` groups before construction. |
| `SACTDoseSummary.from_exposures(...)` | Constructs one SACT summary; `summarize_sact_exposures_by(...)` groups before construction. |
| `OncologyEpisodeEvent` | Resolves oncology-aware facts while retaining episode-event diagnostics. |

`OncologyEpisode` is the main entry point for an episode-centred oncology analysis. Keep the object attached to its SQLAlchemy session while accessing properties that traverse related events or resolve vocabulary-backed concept groups:

```python
from sqlalchemy.orm import Session

from omop_alchemy.toolkit.analytics.oncology import OncologyEpisode

with Session(engine) as session:
    episode = session.get(OncologyEpisode, episode_id)
    if episode is None:
        raise LookupError(f"Unknown episode: {episode_id}")

    treatment_episodes = episode.child_treatment_episodes
    modalities = episode.structural_modalities
    sact = episode.sact_dose_summaries_by_drug_concept
    radiotherapy = episode.rt_dose_summaries_by_site
```

The episode includes events linked directly to it and events linked to its direct children. This supports a regimen whose drug exposures or procedures are recorded against cycle-level child episodes without flattening the episode hierarchy itself.

```mermaid
flowchart TD
    OE["OncologyEpisode"] --> Direct["Events linked directly to this episode"]
    OE --> Children["child_treatment_episodes"]
    Children --> ChildEvents["Events linked to those children<br/>(e.g. cycle-level drug exposures)"]
    Direct --> Pool["Evidence pool for<br/>modalities, dose summaries, weight loss"]
    ChildEvents --> Pool
```

### Modality evidence

An episode can contain evidence for more than one treatment modality. `structural_modalities` and `concept_modalities` therefore return sets rather than forcing the record into a single label:

- structural evidence treats any linked drug exposure as SACT evidence and uses governed concepts for radiotherapy, surgery, and diagnostic or staging procedures;
- concept evidence requires drug exposures to belong to the governed SACT concept set as well.

Comparing the two sets makes source-structure and terminology disagreements visible:

```python
structural = episode.structural_modalities
governed = episode.concept_modalities

if structural != governed:
    review_episode_modality(episode.episode_id, structural, governed)
```

When a caller needs one value, `structural_modality` and `concept_modality` apply a deterministic order: radiotherapy, surgery, diagnostic or staging, then SACT. This is a stable tie-break for mixed evidence, not a statement of clinical importance. Use the plural properties when mixed treatment matters to the analysis.

```mermaid
flowchart LR
    RT["Radiotherapy"] --> SUR["Surgery"] --> DX["Diagnostic / Staging"] --> SACT["SACT"]
```

The single-value properties return the first modality in this order for which the episode has evidence.

### Treatment summaries

`sact_exposures` contains linked exposures whose concepts belong to the governed SACT set. `sact_dose_summaries_by_drug_concept` groups them by drug concept; `sact_dose_summary` provides an all-SACT summary. The summary keeps source units and carries a `DoseEvaluability` result. Mixed units or missing quantities remain visible instead of being presented as a valid combined dose.

`rt_procedures` applies the governed radiotherapy procedure set. The quantity-based properties `rt_dose_summary` and `rt_dose_summaries_by_site` summarize the resolved procedures. They add no dose-measurement query.

For delivered external-beam dose, `read_rt_dose_measurements(session, procedure_ids)` reads the governed procedure-linked measurements in batches. Each `RTDoseMeasurement` preserves the recorded value and unit and exposes the normalized `dose_gy` for a positive, finite reading in a supported unit. A caller can supply local `unit_rules` when the source uses local unit concepts.

For an episode, `rt_dose_measurements` performs that read on first access. `summarize_rt_dose_by_site()` reuses the cached result and attaches `RTDoseCoverage` and `dose_evaluability` to each summary.

```python
summaries = episode.summarize_rt_dose_by_site(comparable_groups=reviewed_site_keys)
for summary in summaries:
    coverage = summary.dose_coverage
    if coverage is not None:
        print(coverage.n_with_one_valid_dose, coverage.n_distinct_procedures)
    if summary.dose_evaluability.evaluable:
        print(summary.group_key, summary.total_dose_gy)
```

The summary's `n_procedures` counts its input rows. Dose coverage counts distinct procedures and identifies missing, invalid, incompatible, or competing readings. A `total_dose_gy` requires complete coverage and a group key included in `comparable_groups`. Include a key only after confirming that its deliveries describe the same target and dose scope. A care-plan identifier alone supplies grouping without establishing comparability.

`summarize_rt_procedures_by(procedures, key, dose_measurements=readings, comparable_groups=reviewed_keys)` provides the same aggregation without an episode.

`OncologyProcedure` and `OncologyDrugExposure` expose the same governed classifications on individual facts. `OncologyEpisodeEvent` retains resolution diagnostics when a linked event cannot be loaded.

### Condition modifiers and preferred stage

The oncology package publishes lazy governed concept specifications for T, N,
M, and group stage, tumour grade, and metastatic disease. Laterality and tumour
size are exposed as governed scalar accessors. These declarations consume
the optional `omop-alchemy[semantics]` dependency. Importing the module does not expand a vocabulary or
contact a database.

Stage selection is a query policy over an already filtered canonical modifier
source enriched with `modifier_concept_code`. By default, pathological codes
(trimmed, case-insensitive codes beginning with `p`) rank before clinical codes
(beginning with `c`), with unclassified codes retained as fallback. Time and
canonical modifier identity then break ties deterministically.

```python
from omop_alchemy.toolkit.analytics.oncology import preferred_stage_select

# Earliest pathological, otherwise earliest clinical, otherwise unclassified.
preferred = preferred_stage_select(
    stage_modifiers,
    concept_code_column="modifier_concept_code",
)
```

The preference is immutable and query-scoped. Override it explicitly rather
than changing process-global state:

```python
from omop_alchemy.toolkit.analytics.oncology import StageSelectionSpec
from omop_alchemy.toolkit.core.modifiers import ModifierSelectionPolicy

clinical_first = preferred_stage_select(
    stage_modifiers,
    spec=StageSelectionSpec.clinical_first(),
    concept_code_column="modifier_concept_code",
)

chronological = preferred_stage_select(
    stage_modifiers,
    spec=StageSelectionSpec.chronological_only(),
)

latest_pathological = preferred_stage_select(
    stage_modifiers,
    spec=StageSelectionSpec(
        temporal_policy=ModifierSelectionPolicy.latest,
    ),
    concept_code_column="modifier_concept_code",
)
```

Basis-ranked selection requires an enriched source and an explicit
`concept_code_column=`. Chronological-only selection does not require the
enrichment. An empty basis priority disables pathological/clinical preference;
a non-empty priority must contain every `StageBasis` exactly once.

::: omop_alchemy.toolkit.analytics.oncology.condition_modifiers

::: omop_alchemy.toolkit.analytics.oncology.OncologyEpisode
    options:
      inherited_members: true
      members:
        - is_disease_episode
        - is_overarching
        - is_treatment_episode
        - is_treatment_regimen
        - is_treatment_cycle
        - primary_episode
        - child_treatment_episodes
        - structural_modalities
        - structural_modality
        - concept_modalities
        - concept_modality
        - child_treatment_episodes_by_modality
        - child_treatment_episodes_by_concept_modality
        - rt_procedures
        - rt_dose_measurements
        - summarize_rt_dose_by_site
        - rt_dose_summaries_by_site
        - rt_dose_summary
        - sact_exposures
        - sact_dose_summaries_by_drug_concept
        - sact_dose_summary
        - ctcae_weight_loss_grade
        - martin_weight_loss_grade
        - critical_weight_loss_grade
        - critical_weight_loss_summary

::: omop_alchemy.toolkit.analytics.oncology.RTDoseSummary
    options:
      members:
        - from_procedures

::: omop_alchemy.toolkit.analytics.oncology.RTDoseCoverage

::: omop_alchemy.toolkit.analytics.oncology.RTDoseMeasurement

::: omop_alchemy.toolkit.analytics.oncology.read_rt_dose_measurements

::: omop_alchemy.toolkit.analytics.oncology.SACTDoseSummary
    options:
      members:
        - from_exposures

## Body metrics

| API | Capability |
|---|---|
| `MeasurementReading.from_measurement(...)` | Reduces an OMOP measurement to the fields used by calculations and records its resolution source. |
| `MeasurementSeriesMixin` | Resolves normalised measurement series for an episode. |
| `WeightTrajectoryMixin` | Exposes normalised weight and height, BMI, BSA, windowed change, trajectories, and a dict-shaped typed summary. |
| `WeightChange` | Represents percentage change and whether it was evaluable; unevaluable change has `pct_change=None`. |
| `WeightTrajectorySummary` | Types the DataFrame- and JSON-friendly mapping returned by `weight_trajectory_summary()`. |

`WeightTrajectoryMixin` turns an episode's weight measurements and the person's height measurements into a normalised longitudinal view. Weight is converted to kilograms, height to centimetres, and measurements with missing or unrecognised units are excluded from calculations.

An episode that includes the mixin can produce a compact, tabular summary:

```python
summary = episode.weight_trajectory_summary()

print(summary["baseline_weight_kg"])
print(summary["latest_weight_kg"])
print(summary["pct_change_from_baseline"])
print(summary["pct_change_from_baseline_evaluable"])
```

The baseline is the first normalised weight in the resolved episode series and the latest weight is the last. Percentage change is negative for weight loss. A result separates its value from evaluability so that missing evidence is not confused with zero change.

`pct_change_over(days)` compares the latest reading with the earliest reading inside the requested look-back period. `pct_change_trajectory()` returns every normalised point relative to baseline. `sustained_loss()` asks whether the final consecutive readings all meet a configurable loss threshold. These are deliberately distinct questions; choose the one that matches the analysis rather than treating them as interchangeable summaries of weight loss.

Body-metric defaults resolve governed measurement and unit concepts. A deployment that uses local concepts can supply its own `BodyMetricRules` on the episode class.

::: omop_alchemy.toolkit.analytics.body_metrics.MeasurementReading
    options:
      members:
        - from_measurement

::: omop_alchemy.toolkit.analytics.body_metrics.WeightTrajectoryMixin
    options:
      members:
        - weight_readings
        - height_readings_cm
        - height_m
        - baseline_weight
        - latest_weight
        - baseline_bmi
        - baseline_bsa_mosteller_m2
        - pct_change_from_baseline
        - pct_change_over
        - pct_change_trajectory
        - sustained_loss
        - weight_trajectory_summary

## Adverse events

| API | Policy |
|---|---|
| `ctcae_weight_loss_grade(...)` | Grades percentage weight loss against CTCAE-style bins. |
| `martin_weight_loss_grade(...)` | Applies the Martin et al. BMI-adjusted matrix. |
| `critical_weight_loss_grade(...)` | Uses the Martin matrix when BMI is available and otherwise falls back to CTCAE-style bins. |

The adverse-event functions apply grading policy to an already calculated percentage change and, where available, BMI:

```python
from omop_alchemy.toolkit.analytics.adverse_events import (
    critical_weight_loss_grade,
)

grade = critical_weight_loss_grade(
    pct_change=-8.2,
    bmi=21.4,
)
```

`martin_weight_loss_grade()` applies the BMI-adjusted Martin et al. matrix. `ctcae_weight_loss_grade()` applies the CTCAE v5.0 physiological percentage-loss thresholds but does not infer intervention qualifiers such as hospitalisation, tube feeding, or parenteral nutrition. `critical_weight_loss_grade()` uses the Martin matrix when both percentage change and BMI are available and otherwise falls back to the percentage-only CTCAE-style grade.

All three return `None` when the inputs needed by that policy are unavailable. They do not retrieve measurements or choose a baseline; those decisions remain in the body-metric layer.

::: omop_alchemy.toolkit.analytics.adverse_events
