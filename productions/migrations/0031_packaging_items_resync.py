from django.db import migrations

# Pozycje usunięte z checklisty pakowania (oznaczone "Do usunięcia" w
# zaktualizowanym formularzu CD-00002055) - kasujemy istniejące wiersze,
# żeby nie zostały "osierocone" po zmianie choices. Stare, ogólne 'ean' też
# usuwamy - zastąpione trzema osobnymi pozycjami (folia/etykieta/karton),
# których nie da się sensownie wypełnić z jednej starej odpowiedzi.
REMOVED_ITEMS = ['logo', 'sklad_receptury', 'wypelnienie', 'ean']

NEW_ITEMS = [
    'zgodny_wzorcowa', 'zgodny_protokol', 'sap_folia', 'sap_kartonik', 'sap_kubeczek',
    'sap_wieko', 'sap_platynka', 'sap_etykieta', 'sap_toper',
    'ean_folia', 'ean_etykieta', 'ean_karton',
]


def resync_packaging_items(apps, schema_editor):
    ChecklistAfter = apps.get_model('productions', 'ChecklistAfter')
    PackagingItem = apps.get_model('productions', 'PackagingItem')

    PackagingItem.objects.filter(item__in=REMOVED_ITEMS).delete()

    for checklist in ChecklistAfter.objects.all():
        existing = set(checklist.packaging_items.values_list('item', flat=True))
        for item in NEW_ITEMS:
            if item not in existing:
                PackagingItem.objects.create(checklist=checklist, item=item)


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('productions', '0030_checklistbefore_ean_etykieta_status_and_more'),
    ]

    operations = [
        migrations.RunPython(resync_packaging_items, noop_reverse),
    ]
