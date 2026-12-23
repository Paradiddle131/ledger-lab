select * from (
    {{ feed_measures(
        'nhtsa-complaints', 'nhtsa_complaints_sample', record='odino', day='ldate',
        coded=['maketxt', 'modeltxt', 'yeartxt', 'crash', 'fire', 'injured', 'deaths', 'compdesc', 'prod_type'],
        texts=['cdescr'],
    ) }}
) as complaints
union all
select * from (
    {{ feed_measures(
        'nhtsa-recalls', 'nhtsa_recalls_sample', record='campno', day='rcdate',
        coded=['maketxt', 'modeltxt', 'yeartxt', 'compname', 'mfgname', 'rcltypecd', 'do_not_drive', 'potaff'],
        texts=['desc_defect', 'conequence_defect', 'corrective_action'],
    ) }}
) as recalls
