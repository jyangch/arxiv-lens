"""Domain profiles, built-in arXiv category presets, and custom topic loading."""

from dataclasses import dataclass, replace
import json
import os
import re

from core import config

_SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9_]{0,31}$')
_COLOR_RE = re.compile(
    r'^(?:#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})'
    r'|rgba?\(\s*(?:\d{1,3}%?\s*,\s*){2}\d{1,3}%?'
    r'(?:\s*,\s*(?:0|1|0?\.\d+|1\.0+))?\s*\))$'
)
_MIN_CUSTOM_TOPICS = 2
_MAX_CUSTOM_TOPICS = 20

# curated 16-color light/dark chip palette: (light_fg, light_bg, dark_fg, dark_bg)
TOPIC_COLOR_PALETTE: tuple[tuple[str, str, str, str], ...] = (
    ('#b45309', '#fef3c7', '#fbbf24', 'rgba(251, 191, 36, 0.16)'),
    ('#c2410c', '#ffedd5', '#fb923c', 'rgba(251, 146, 60, 0.16)'),
    ('#be185d', '#fce7f3', '#f472b6', 'rgba(244, 114, 182, 0.16)'),
    ('#b91c1c', '#fee2e2', '#f87171', 'rgba(248, 113, 113, 0.16)'),
    ('#9f1239', '#ffe4e6', '#fda4af', 'rgba(253, 164, 175, 0.16)'),
    ('#0f766e', '#ccfbf1', '#5eead4', 'rgba(94, 234, 212, 0.16)'),
    ('#0369a1', '#e0f2fe', '#7dd3fc', 'rgba(125, 211, 252, 0.16)'),
    ('#6d28d9', '#ede9fe', '#c4b5fd', 'rgba(196, 181, 253, 0.16)'),
    ('#1d4ed8', '#dbeafe', '#93c5fd', 'rgba(147, 197, 253, 0.16)'),
    ('#4338ca', '#e0e7ff', '#a5b4fc', 'rgba(165, 180, 252, 0.16)'),
    ('#4d7c0f', '#ecfccb', '#bef264', 'rgba(190, 242, 100, 0.16)'),
    ('#047857', '#d1fae5', '#6ee7b7', 'rgba(110, 231, 183, 0.16)'),
    ('#15803d', '#dcfce7', '#86efac', 'rgba(134, 239, 172, 0.16)'),
    ('#7e22ce', '#f3e8ff', '#d8b4fe', 'rgba(216, 180, 254, 0.16)'),
    ('#0e7490', '#cffafe', '#67e8f9', 'rgba(103, 232, 249, 0.16)'),
    ('#475569', '#f1f5f9', '#cbd5e1', 'rgba(203, 213, 225, 0.14)'),
)

_ASTRO_METHOD_TAGS: tuple[str, ...] = ('Observation', 'Modeling', 'Simulation', 'Theory')
_HEP_METHOD_TAGS: tuple[str, ...] = ('Experiment', 'Modeling', 'Simulation', 'Theory')
_GENERAL_METHOD_TAGS: tuple[str, ...] = ('Experiment', 'Method', 'Simulation', 'Theory')


@dataclass(frozen=True)
class TopicSpec:
    """Metadata and light/dark colors for one report topic category."""

    slug: str
    short: str
    label: str
    label_en: str
    light_fg: str
    light_bg: str
    dark_fg: str
    dark_bg: str


@dataclass(frozen=True)
class DomainProfile:
    """Complete domain configuration for an arXiv Lens instance."""

    key: str
    name_zh: str
    name_en: str
    role_zh: str
    abbreviations_hint: str
    topics: tuple[TopicSpec, ...]
    method_tags: tuple[str, ...] = _ASTRO_METHOD_TAGS
    topic_rules_zh: str = ''
    is_legacy_he: bool = False


def _make_topics(rows: tuple[tuple[str, str, str, str], ...]) -> tuple[TopicSpec, ...]:
    """Build ``TopicSpec`` tuples assigning curated light/dark colors cyclically."""
    out: list[TopicSpec] = []
    for idx, (slug, short, label, label_en) in enumerate(rows):
        light_fg, light_bg, dark_fg, dark_bg = TOPIC_COLOR_PALETTE[idx % len(TOPIC_COLOR_PALETTE)]
        out.append(TopicSpec(slug, short, label, label_en, light_fg, light_bg, dark_fg, dark_bg))
    return tuple(out)


_HE_TOPICS: tuple[TopicSpec, ...] = _make_topics(
    (
        ('grb', 'GRB', '伽马射线暴（GRB）', 'Gamma-Ray Bursts (GRB)'),
        ('efxt', 'FXT/EP', '快 X 射线暂现源（FXT / EP）', 'Fast X-ray Transients (FXT / EP)'),
        ('frb', 'FRB', '快速射电暴（FRB）', 'Fast Radio Bursts (FRB)'),
        (
            'sne_kn',
            'SNe/KN',
            '超新星与千新星（SNe / Kilonova / FBOT）',
            'Supernovae & Kilonovae (SNe / KN)',
        ),
        (
            'tde_qpe',
            'TDE/QPE',
            '潮汐瓦解与核区暂现源（TDE / QPE）',
            'TDEs & Nuclear Transients (TDE / QPE)',
        ),
        (
            'ns_psr',
            'NS/PSR',
            '中子星、脉冲星与磁星（NS / Pulsar / Magnetar）',
            'Neutron Stars, Pulsars & Magnetars (NS / PSR)',
        ),
        (
            'xrb_wd',
            'XRB/WD',
            'X 射线双星、白矮星新星与恒星耀发（XRB / ULX / CV / Nova）',
            'X-ray Binaries, ULXs & Accreting WDs (XRB / WD)',
        ),
        (
            'gw',
            'GW',
            '致密双星并合与引力波（GW / Mergers）',
            'Gravitational Waves & Mergers (GW)',
        ),
        (
            'bh_gr',
            'BH/GR',
            '黑洞强场引力与视界物理（BH / Strong Gravity / EHT / Sgr A*）',
            'Black Hole Physics & Strong Gravity (BH / GR)',
        ),
        (
            'agn',
            'AGN',
            '活动星系核、耀变体与喷流（AGN / Blazar / Jets）',
            'AGN, Blazars & Relativistic Jets (AGN)',
        ),
        (
            'snr_icm',
            'SNR/ICM',
            '超新星遗迹、银盘扩散辐射与星系团（SNR / ISM / ICM）',
            'SNRs, Diffuse ISM & Galaxy Clusters (SNR / ICM)',
        ),
        (
            'vhe',
            'VHE',
            '甚高能与超高能伽马天文（VHE / PeVatron）',
            'TeV-PeV Gamma-Ray Astronomy (VHE)',
        ),
        (
            'cr_nu',
            'CR/ν',
            '宇宙射线与高能中微子（CR / UHECR / HE ν）',
            'Cosmic Rays & High-Energy Neutrinos (CR / ν)',
        ),
        (
            'dm_alp',
            'DM/ALP',
            '暗物质、轴子与天体粒子新物理（DM / ALP / PBH / New Physics）',
            'Dark Matter, Axions & New Physics (DM / ALP)',
        ),
        (
            'plasma',
            'Plasma',
            '高能等离子体、激波与辐射机制（Plasma / MHD / Shocks / Radiation）',
            'High-Energy Plasma, Shocks & Radiation (Plasma)',
        ),
        (
            'inst_ml',
            'Inst/ML',
            '高能仪器载荷、标定管线与统计机器学习（Instrumentation / Pipelines / ML）',
            'Instrumentation, Missions & Methods (Inst / ML)',
        ),
    )
)

BUILTIN_PROFILES: dict[str, DomainProfile] = {
    'astro-ph.HE': DomainProfile(
        key='astro-ph.HE',
        name_zh='高能天体物理',
        name_en='High-Energy Astrophysics',
        role_zh='资深高能天体物理学家',
        abbreviations_hint='GRB、AGN、SN、PSR、FRB、TDE',
        topics=_HE_TOPICS,
        method_tags=_ASTRO_METHOD_TAGS,
        is_legacy_he=True,
    ),
    'astro-ph.GA': DomainProfile(
        key='astro-ph.GA',
        name_zh='星系天体物理',
        name_en='Astrophysics of Galaxies',
        role_zh='资深星系天体物理学家',
        abbreviations_hint='JWST、ALMA、ISM、CGM、SFR、AGN、IMF、GMC',
        topics=_make_topics(
            (
                (
                    'high_z',
                    'High-z',
                    '高红移星系与早期宇宙（High-z / JWST）',
                    'High-z Galaxies & JWST (High-z)',
                ),
                (
                    'gal_evo',
                    'Evolution',
                    '星系形成、演化与标度关系（Galaxy Evolution）',
                    'Galaxy Formation & Evolution (Evolution)',
                ),
                (
                    'ism_cgm',
                    'ISM/CGM',
                    '星际介质、尘埃与星系周介质（ISM / Dust / CGM）',
                    'ISM, Dust & CGM (ISM / CGM)',
                ),
                (
                    'star_form',
                    'Star Form',
                    '恒星形成、分子云与初始质量函数（Star Formation / IMF）',
                    'Star Formation & Molecular Clouds (Star Form)',
                ),
                (
                    'mw_lg',
                    'MW/LG',
                    '银河系结构、本星系群与矮星系（Milky Way / Local Group）',
                    'Milky Way & Local Group (MW / LG)',
                ),
                (
                    'clusters',
                    'Clusters',
                    '星团、球状星团与核星团（Star Clusters）',
                    'Star & Globular Clusters (Clusters)',
                ),
                (
                    'agn_fb',
                    'AGN/FB',
                    '超大质量黑洞、活动星系核与反馈（SMBH / AGN Feedback）',
                    'SMBHs, AGN & Feedback (AGN / FB)',
                ),
                (
                    'dynamics',
                    'Dynamics',
                    '星系动力学、并合与暗物质晕（Dynamics / Mergers / Halos）',
                    'Galaxy Dynamics, Mergers & Halos (Dynamics)',
                ),
                (
                    'surveys_ml',
                    'Surveys/ML',
                    '星系巡天、管线与机器学习方法（Surveys / Pipelines / ML）',
                    'Surveys, Pipelines & ML (Surveys / ML)',
                ),
            )
        ),
        method_tags=_ASTRO_METHOD_TAGS,
    ),
    'astro-ph.CO': DomainProfile(
        key='astro-ph.CO',
        name_zh='宇宙学与河外天体物理',
        name_en='Cosmology and Nongalactic Astrophysics',
        role_zh='资深宇宙学家',
        abbreviations_hint='CMB、BAO、LSS、ΛCDM、DESI、JWST、GW、PBH',
        topics=_make_topics(
            (
                (
                    'cmb',
                    'CMB',
                    '宇宙微波背景辐射与偏振（CMB）',
                    'Cosmic Microwave Background (CMB)',
                ),
                (
                    'lss_bao',
                    'LSS/BAO',
                    '大尺度结构、重子声学振荡与红移畸变（LSS / BAO / RSD）',
                    'Large-Scale Structure & BAO (LSS / BAO)',
                ),
                (
                    'dark_energy',
                    'DE/MG',
                    '暗能量、哈勃张力与修改引力（Dark Energy / H0 / MG）',
                    'Dark Energy, H0 & Modified Gravity (DE / MG)',
                ),
                (
                    'dark_matter',
                    'DM/PBH',
                    '暗物质、原初黑洞与微物理约束（Dark Matter / PBH）',
                    'Dark Matter & PBHs (DM / PBH)',
                ),
                (
                    'inflation',
                    'Early Univ',
                    '暴胀、原初扰动与早期宇宙（Inflation / Early Universe）',
                    'Inflation & Early Universe (Early Univ)',
                ),
                (
                    'reion_21cm',
                    '21cm/EoR',
                    '再电离时期、21 cm 与星系际介质（EoR / 21cm / IGM）',
                    'Reionization, 21cm & IGM (21cm / EoR)',
                ),
                (
                    'lensing',
                    'Lensing',
                    '引力透镜与宇宙剪切（Gravitational Lensing）',
                    'Strong & Weak Lensing (Lensing)',
                ),
                (
                    'clusters',
                    'Clusters',
                    '星系团宇宙学与 SZ 效应（Galaxy Clusters / SZ）',
                    'Galaxy Clusters & SZ Effect (Clusters)',
                ),
                (
                    'surveys_ml',
                    'Surveys/ML',
                    '宇宙学巡天、模拟与统计推断（Surveys / SBI / ML）',
                    'Surveys, Emulators & Inference (Surveys / ML)',
                ),
            )
        ),
        method_tags=_ASTRO_METHOD_TAGS,
    ),
    'astro-ph.SR': DomainProfile(
        key='astro-ph.SR',
        name_zh='太阳与恒星物理',
        name_en='Solar and Stellar Astrophysics',
        role_zh='资深太阳与恒星物理学家',
        abbreviations_hint='CME、MHD、RGB、AGB、WD、SN、YSO、Gaia',
        topics=_make_topics(
            (
                (
                    'solar',
                    'Solar',
                    '太阳物理、日冕加热与耀斑（Solar Physics）',
                    'Solar Physics, Corona & Flares (Solar)',
                ),
                (
                    'evolution',
                    'Evolution',
                    '恒星结构、内部演化与核合成（Stellar Structure & Evolution）',
                    'Stellar Structure & Evolution (Evolution)',
                ),
                (
                    'seismo',
                    'Seismo',
                    '星震学、恒星自转与磁场（Asteroseismology / Magnetism）',
                    'Asteroseismology & Magnetism (Seismo)',
                ),
                (
                    'binaries',
                    'Binaries',
                    '双星演化、致密伴星与并合（Binaries / Compact Remnants）',
                    'Binaries & Compact Remnants (Binaries)',
                ),
                (
                    'massive',
                    'Massive',
                    '大质量恒星、星风与核坍缩前身星（Massive Stars / Winds）',
                    'Massive Stars & Stellar Winds (Massive)',
                ),
                (
                    'star_form',
                    'YSO/SF',
                    '原恒星、吸积盘与星团形成（YSO / Protostars）',
                    'Protostars & Star Formation (YSO / SF)',
                ),
                (
                    'abundances',
                    'Spectra',
                    '恒星大气、化学丰度与贫金属星（Atmospheres / Abundances）',
                    'Atmospheres & Abundances (Spectra)',
                ),
                (
                    'variables',
                    'Variables',
                    '变星、新星与恒星暂现源（Variables / Transients）',
                    'Variable Stars & Transients (Variables)',
                ),
                (
                    'inst_ml',
                    'Inst/ML',
                    '巡天光谱、星表与机器学习方法（Catalogs / Pipelines / ML）',
                    'Surveys, Catalogs & ML (Inst / ML)',
                ),
            )
        ),
        method_tags=_ASTRO_METHOD_TAGS,
    ),
    'astro-ph.EP': DomainProfile(
        key='astro-ph.EP',
        name_zh='地球与行星天体物理',
        name_en='Earth and Planetary Astrophysics',
        role_zh='资深行星天体物理学家',
        abbreviations_hint='JWST、TESS、RV、TTV、GCM、KBO、NEO',
        topics=_make_topics(
            (
                (
                    'detection',
                    'Detection',
                    '系外行星探测、掩星与视向速度（Detection / Demographics）',
                    'Exoplanet Detection & Demographics (Detection)',
                ),
                (
                    'atmospheres',
                    'Atmos',
                    '系外行星大气、透射光谱与气候（Atmospheres / JWST）',
                    'Exoplanet Atmospheres & Climate (Atmos)',
                ),
                (
                    'formation',
                    'Disks/Form',
                    '原行星盘、尘埃生长与行星形成（Protoplanetary Disks / Formation）',
                    'Protoplanetary Disks & Formation (Disks / Form)',
                ),
                (
                    'dynamics',
                    'Dynamics',
                    '行星轨道动力学、共振与潮汐演化（Orbital Dynamics / Tides）',
                    'Orbital Dynamics & Tides (Dynamics)',
                ),
                (
                    'interiors',
                    'Interiors',
                    '行星内部结构、宜居性与磁场（Interiors / Habitability）',
                    'Interiors & Habitability (Interiors)',
                ),
                (
                    'solar_sys',
                    'Solar Sys',
                    '太阳系行星、卫星与环系统（Solar System Planets / Moons）',
                    'Solar System Planets & Moons (Solar Sys)',
                ),
                (
                    'small_bodies',
                    'Small Body',
                    '小行星、彗星与柯伊伯带天体（Asteroids / Comets / KBOs）',
                    'Asteroids, Comets & KBOs (Small Body)',
                ),
                (
                    'inst_ml',
                    'Inst/ML',
                    '高对比度成像、仪器与反演算法（High-Contrast / Pipelines / ML）',
                    'Instrumentation & Retrieval Methods (Inst / ML)',
                ),
            )
        ),
        method_tags=_ASTRO_METHOD_TAGS,
    ),
    'astro-ph.IM': DomainProfile(
        key='astro-ph.IM',
        name_zh='天文仪器与方法',
        name_en='Instrumentation and Methods for Astrophysics',
        role_zh='资深天文仪器与方法学家',
        abbreviations_hint='CCD、CMOS、AO、VLBI、MCMC、SBI、GPU、JWST',
        topics=_make_topics(
            (
                (
                    'opt_ir',
                    'Opt/IR',
                    '光学与红外望远镜、自适应光学与光谱仪（Optical / IR / AO）',
                    'Optical, IR & Adaptive Optics (Opt / IR)',
                ),
                (
                    'radio_mm',
                    'Radio/mm',
                    '射电干涉阵、毫米波与亚毫米波载荷（Radio / mm / VLBI）',
                    'Radio, mm & Interferometry (Radio / mm)',
                ),
                (
                    'he_astro',
                    'X/Gamma',
                    'X 射线、伽马射线与多信使探测器（X-ray / Gamma / Multi-Messenger）',
                    'High-Energy & Multi-Messenger Inst (X / Gamma)',
                ),
                (
                    'detectors',
                    'Detectors',
                    '传感器、低温探测器与光学标定（Detectors / Calibration）',
                    'Detectors, Optics & Calibration (Detectors)',
                ),
                (
                    'pipelines',
                    'Pipelines',
                    '数据处理管线、测光与星表释出（Pipelines / Catalogs / DR）',
                    'Data Pipelines & Releases (Pipelines)',
                ),
                (
                    'stats',
                    'Stats',
                    '贝叶斯推断、时域统计与信号提取（Statistics / Inference）',
                    'Statistics & Inference (Stats)',
                ),
                (
                    'ml_astro',
                    'ML/AI',
                    '天文机器学习、基础模型与模拟推断（ML / AI / SBI）',
                    'Machine Learning & AI (ML / AI)',
                ),
                (
                    'sim_soft',
                    'Software',
                    '数值模拟代码、高性能计算与开源软件（Simulations / HPC / Software）',
                    'Simulations, HPC & Software (Software)',
                ),
            )
        ),
        method_tags=_ASTRO_METHOD_TAGS,
    ),
    'gr-qc': DomainProfile(
        key='gr-qc',
        name_zh='广义相对论与量子宇宙学',
        name_en='General Relativity and Quantum Cosmology',
        role_zh='资深广义相对论与引力物理学家',
        abbreviations_hint='GR、GW、BBH、BNS、QNM、PN、LIGO、LISA、AdS/CFT',
        topics=_make_topics(
            (
                (
                    'gw',
                    'GW',
                    '引力波波形、数据分析与探测（GW Waveforms / Data）',
                    'Gravitational Waves & Data Analysis (GW)',
                ),
                (
                    'bh',
                    'Black Holes',
                    '黑洞热力学、准正规模与强场物理（Black Holes / QNMs）',
                    'Black Hole Physics & QNMs (Black Holes)',
                ),
                (
                    'num_rel',
                    'NumRel',
                    '数值相对论与致密双星模拟（Numerical Relativity）',
                    'Numerical Relativity (NumRel)',
                ),
                (
                    'mod_grav',
                    'ModGrav',
                    '修改引力理论与广相实验检验（Modified Gravity / Tests of GR）',
                    'Modified Gravity & Tests of GR (ModGrav)',
                ),
                (
                    'cosmo_gr',
                    'Cosmology',
                    '相对论宇宙学、暴胀与暗能量（Relativistic Cosmology）',
                    'Relativistic Cosmology (Cosmology)',
                ),
                (
                    'q_grav',
                    'QGrav',
                    '量子引力、全息对偶与半经典效应（Quantum Gravity / Holography）',
                    'Quantum Gravity & Holography (QGrav)',
                ),
                (
                    'math_gr',
                    'MathGR',
                    '数学相对论、精确解与奇点定理（Mathematical Relativity）',
                    'Mathematical Relativity (MathGR)',
                ),
                (
                    'inst_methods',
                    'Inst/Methods',
                    '引力波探测器技术与推断算法（Detectors / Methods）',
                    'Detectors & Inference Methods (Inst / Methods)',
                ),
            )
        ),
        method_tags=_ASTRO_METHOD_TAGS,
    ),
    'hep-ph': DomainProfile(
        key='hep-ph',
        name_zh='高能物理唯象学',
        name_en='High Energy Physics - Phenomenology',
        role_zh='资深高能物理唯象学家',
        abbreviations_hint='SM、BSM、LHC、QCD、EFT、DM、ALP、CPV',
        topics=_make_topics(
            (
                (
                    'higgs',
                    'Higgs/EW',
                    '希格斯物理、电弱对称破缺与有效场论（Higgs / EW / SMEFT）',
                    'Higgs, Electroweak & EFT (Higgs / EW)',
                ),
                (
                    'bsm_dm',
                    'BSM/DM',
                    '超出标准模型新物理与暗物质（BSM / Dark Matter / ALP）',
                    'BSM Physics & Dark Matter (BSM / DM)',
                ),
                (
                    'neutrinos',
                    'Neutrinos',
                    '中微子质量、振荡与轻子生成（Neutrinos / Leptogenesis）',
                    'Neutrino Physics & Leptogenesis (Neutrinos)',
                ),
                (
                    'flavor',
                    'Flavor',
                    '味物理、CP 破坏与重味强子衰变（Flavor / CPV / B-Physics）',
                    'Flavor Physics & CPV (Flavor)',
                ),
                (
                    'qcd',
                    'QCD/Hadron',
                    '微扰与非微扰 QCD、强子谱与重离子（QCD / Hadrons）',
                    'QCD & Hadron Physics (QCD / Hadron)',
                ),
                (
                    'collider',
                    'Collider',
                    '对撞机唯象、喷注与精度计算（Collider Pheno / LHC）',
                    'Collider Phenomenology (Collider)',
                ),
                (
                    'astropart',
                    'Astropart',
                    '粒子宇宙学、相变与天体粒子（Astroparticle / Cosmology）',
                    'Astroparticle & Cosmology (Astropart)',
                ),
                (
                    'tools_ml',
                    'Tools/ML',
                    '蒙特卡罗工具、振幅计算与机器学习（MC Tools / ML）',
                    'Tools, Amplitudes & ML (Tools / ML)',
                ),
            )
        ),
        method_tags=_HEP_METHOD_TAGS,
    ),
    'general': DomainProfile(
        key='general',
        name_zh='前沿科研文献',
        name_en='Research Literature',
        role_zh='资深科研文献研究员',
        abbreviations_hint='领域内约定俗成的英文缩写与专有名词',
        topics=_make_topics(
            (
                (
                    'theory',
                    'Theory',
                    '理论分析与基础机制（Theory & Foundations）',
                    'Theory & Foundations (Theory)',
                ),
                (
                    'methods',
                    'Methods',
                    '新方法、算法与建模框架（Methods & Algorithms）',
                    'Methods & Algorithms (Methods)',
                ),
                (
                    'empirical',
                    'Empirical',
                    '实验、观测与实证评估（Experiments & Empirical Studies）',
                    'Experiments & Empirical Studies (Empirical)',
                ),
                (
                    'applications',
                    'Apps',
                    '跨领域应用与问题求解（Applications）',
                    'Applications (Apps)',
                ),
                (
                    'systems',
                    'Systems',
                    '系统、工具、仪器与数据集（Systems, Tools & Datasets）',
                    'Systems, Tools & Datasets (Systems)',
                ),
                (
                    'surveys',
                    'Surveys',
                    '综述、基准与元分析（Surveys & Benchmarks）',
                    'Surveys & Benchmarks (Surveys)',
                ),
            )
        ),
        method_tags=_GENERAL_METHOD_TAGS,
    ),
}

_BUILTIN_LOOKUP: dict[str, DomainProfile] = {
    key.lower(): prof for key, prof in BUILTIN_PROFILES.items()
}


def _read_required_str(entry: dict, field: str, context: str) -> str:
    """Return a stripped string field from a topic entry, rejecting non-strings."""
    raw_value = entry.get(field, '')
    if not isinstance(raw_value, str):
        raise ValueError(
            f'{context} field {field!r} must be a string, got {type(raw_value).__name__}'
        )
    return raw_value.strip()


def _read_optional_color(entry: dict, field: str, fallback: str, context: str) -> str:
    """Return a validated optional CSS color string from a topic entry."""
    raw_value = entry.get(field)
    if raw_value is None or raw_value == '':
        return fallback
    if not isinstance(raw_value, str):
        raise ValueError(
            f'{context} color {field!r} must be a string, got {type(raw_value).__name__}'
        )
    cleaned = raw_value.strip()
    return cleaned or fallback


def validate_topic_entries(raw: object) -> tuple[TopicSpec, ...]:
    """Validate a JSON-decoded list of custom topic dicts into ``TopicSpec`` items.

    Missing color fields are assigned cyclically from ``TOPIC_COLOR_PALETTE``.

    Args:
        raw: Decoded JSON payload expected to be a list of 2-20 topic objects.

    Returns:
        Validated tuple of ``TopicSpec`` instances.

    Raises:
        ValueError: If the payload structure, slugs, labels, or colors are invalid.
    """
    if not isinstance(raw, list):
        raise ValueError('topics.json must contain a JSON array of topic objects')
    if not (_MIN_CUSTOM_TOPICS <= len(raw) <= _MAX_CUSTOM_TOPICS):
        raise ValueError(
            f'topics.json must define between {_MIN_CUSTOM_TOPICS} and '
            f'{_MAX_CUSTOM_TOPICS} topics, got {len(raw)}'
        )

    specs: list[TopicSpec] = []
    seen_slugs: set[str] = set()
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f'topic entry #{idx + 1} must be a JSON object')
        context = f'topic entry #{idx + 1}'
        slug = _read_required_str(entry, 'slug', context).lower()
        short = _read_required_str(entry, 'short', context)
        label = _read_required_str(entry, 'label', context)
        label_en = _read_required_str(entry, 'label_en', context)

        if not _SLUG_RE.fullmatch(slug):
            raise ValueError(
                f'{context} has invalid slug {slug!r}; '
                'use lowercase letters, digits, and underscores'
            )
        if slug in seen_slugs:
            raise ValueError(f'duplicate topic slug {slug!r} in topics.json')
        if not short or len(short) > 20:
            raise ValueError(f'topic {slug!r} must have a short label (1-20 chars)')
        if not label:
            raise ValueError(f'topic {slug!r} is missing required "label"')
        if not label_en:
            raise ValueError(f'topic {slug!r} is missing required "label_en"')

        pal_light_fg, pal_light_bg, pal_dark_fg, pal_dark_bg = TOPIC_COLOR_PALETTE[
            idx % len(TOPIC_COLOR_PALETTE)
        ]
        topic_ctx = f'topic {slug!r}'
        light_fg = _read_optional_color(entry, 'light_fg', pal_light_fg, topic_ctx)
        light_bg = _read_optional_color(entry, 'light_bg', pal_light_bg, topic_ctx)
        dark_fg = _read_optional_color(entry, 'dark_fg', pal_dark_fg, topic_ctx)
        dark_bg = _read_optional_color(entry, 'dark_bg', pal_dark_bg, topic_ctx)
        for color_name, color_value in (
            ('light_fg', light_fg),
            ('light_bg', light_bg),
            ('dark_fg', dark_fg),
            ('dark_bg', dark_bg),
        ):
            if not _COLOR_RE.fullmatch(color_value):
                raise ValueError(f'topic {slug!r} has invalid color {color_name}={color_value!r}')

        seen_slugs.add(slug)
        specs.append(TopicSpec(slug, short, label, label_en, light_fg, light_bg, dark_fg, dark_bg))

    return tuple(specs)


def load_custom_topics(path: str) -> tuple[TopicSpec, ...]:
    """Read and validate custom topics from a JSON file path.

    Args:
        path: Absolute path or path relative to the project root.

    Returns:
        Validated tuple of ``TopicSpec`` instances.

    Raises:
        ValueError: If the file cannot be read, parsed, or validated.
    """
    resolved = path if os.path.isabs(path) else os.path.join(config.PROJECT_ROOT, path)
    try:
        with open(resolved, encoding='utf-8') as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f'failed to load TOPICS_FILE {path!r}: {exc}') from exc
    return validate_topic_entries(raw)


def _is_all_astro_categories(categories: tuple[str, ...]) -> bool:
    """Return True when every category belongs to astronomy or general relativity."""
    return bool(categories) and all(
        cat.lower().startswith(config.ASTRO_OBJECT_PREFIXES) for cat in categories
    )


def _build_astro_general_profile() -> DomainProfile:
    """Build a multi-category astrophysics profile based on the ``general`` preset."""
    return replace(
        BUILTIN_PROFILES['general'],
        name_zh='天体物理',
        name_en='Astrophysics',
        role_zh='资深天体物理学家',
        abbreviations_hint='GRB、AGN、SN、JWST、ALMA、GW、ISM、CMB',
        method_tags=_ASTRO_METHOD_TAGS,
    )


def resolve_domain_profile(
    categories: tuple[str, ...] | None = None,
    profile_name: str | None = None,
    topics_file: str | None = None,
) -> DomainProfile:
    """Resolve the active ``DomainProfile`` from categories, preset, and topics file.

    Rules:
    - ``is_legacy_he`` is True ONLY when ``categories == ('astro-ph.HE',)``,
      ``profile_name in ('auto', 'astro-ph.HE')``, and no ``topics_file`` is used.
    - Single category with ``profile_name='auto'`` selects its matching built-in
      preset if available, otherwise ``'general'``.
    - Multi-category feeds with ``profile_name='auto'`` use ``'general'`` (with an
      astrophysics role/method tags when all categories are ``astro-ph*``/``gr-qc``)
      unless a custom ``topics_file`` overrides the topic list.

    Args:
        categories: Active arXiv categories tuple (defaults to ``config.ARXIV_CATEGORIES``).
        profile_name: Profile selector (defaults to ``config.DOMAIN_PROFILE``).
        topics_file: Optional custom JSON topics path (defaults to ``config.TOPICS_FILE``).

    Returns:
        Resolved ``DomainProfile`` instance.

    Raises:
        ValueError: If ``profile_name`` is unknown or ``topics_file`` is invalid.
    """
    active_cats = config.ARXIV_CATEGORIES if categories is None else categories
    selector = (config.DOMAIN_PROFILE if profile_name is None else profile_name).strip() or 'auto'
    selector_lower = selector.lower()
    custom_path = (config.TOPICS_FILE if topics_file is None else topics_file).strip()

    if selector_lower == 'auto':
        if len(active_cats) == 1 and active_cats[0].lower() in _BUILTIN_LOOKUP:
            base = _BUILTIN_LOOKUP[active_cats[0].lower()]
        elif _is_all_astro_categories(active_cats):
            base = _build_astro_general_profile()
        else:
            base = BUILTIN_PROFILES['general']
    elif selector_lower == 'custom':
        base = (
            _build_astro_general_profile()
            if _is_all_astro_categories(active_cats)
            else BUILTIN_PROFILES['general']
        )
    elif selector_lower in _BUILTIN_LOOKUP:
        base = _BUILTIN_LOOKUP[selector_lower]
    else:
        available = ', '.join(sorted(BUILTIN_PROFILES))
        raise ValueError(
            f'unknown DOMAIN_PROFILE={selector!r}; expected auto, custom, or one of: {available}'
        )

    is_exact_he = (
        base.is_legacy_he and config.is_legacy_he_categories(active_cats) and not custom_path
    )
    resolved = replace(base, is_legacy_he=is_exact_he)

    if custom_path:
        custom_topics = load_custom_topics(custom_path)
        resolved = replace(
            resolved,
            topics=custom_topics,
            topic_rules_zh='',
            is_legacy_he=False,
        )

    return resolved
