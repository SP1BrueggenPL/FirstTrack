import base64
import json
from datetime import date
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from .models import (
    ChecklistBefore, EmailLog, EmailSettings, FirstProduction, UserProfile,
    PackagingItem, ProductionPhoto, SensoryParam, SensoryCorrection,
)

_1PX_PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')


def _make_user(username, dept, email=None):
    user = User.objects.create_user(
        username=username, password='x', first_name=username.title(), last_name=dept,
        email=email or f'{username}@example.com',
    )
    user.profile.department = dept
    user.profile.save()
    return user


# Zatwierdzenie checklist (Etap II przed produkcją / sensoryka / pakowanie)
# wymaga teraz wypełnienia wszystkich pól Tak/Nie/Nie dotyczy - testy, które
# tylko klikają "Zatwierdź"/"Dalej", muszą jawnie dosłać te pola.
_FULL_CHECKLIST_BEFORE_STATUS = {
    f'{field}': 'tak' for field in [
        'order_updated_status', 'pwpr_status', 'pwpr_manual_status', 'analysis_form_status', 'zero_sample_status',
        'production_card_status', 'machine_suitable_production_status', 'machine_suitable_packaging_status',
        'packaging_layout_status',
        'collective_label_status', 'date_format_status', 'bom_set_status',
        'ean_etykieta_status', 'ean_karton_status', 'etykieta_umk_status', 'additional_samples_status',
    ]
}
# Linia pakująca (FirstProduction.packaging_line) jest teraz też wymagana do
# zatwierdzenia Etapu II (patrz _checklist_before_fully_filled) - nie jest to
# pole statusu Tak/Nie/Nie dotyczy, stąd osobno od pętli wyżej.
_FULL_CHECKLIST_BEFORE_STATUS['packaging_line'] = 'L1'


def _create_full_checklist_before(prod, **overrides):
    """ChecklistBefore.objects.create(**_FULL_CHECKLIST_BEFORE_STATUS) nie
    działa wprost, odkąd doszła linia pakująca - żyje na FirstProduction, nie
    na ChecklistBefore (patrz ChecklistBeforeForm.packaging_line w forms.py),
    więc trzeba ją rozdzielić i zapisać osobno."""
    data = {**_FULL_CHECKLIST_BEFORE_STATUS, **overrides}
    packaging_line = data.pop('packaging_line', '')
    if packaging_line:
        prod.packaging_line = packaging_line
        prod.save(update_fields=['packaging_line'])
    return ChecklistBefore.objects.create(production=prod, **data)


def _formset_status_fields(prefix, queryset):
    """Pola 'status': 'tak' dla każdego wiersza formsetu (parametry
    sensoryczne / pozycje pakowania) - wymagane przez checklisty, żeby dało
    się zatwierdzić dany etap."""
    return {f'{prefix}-{i}-status': 'tak' for i in range(queryset.count())}


# Zatwierdzenie pakowania (Etap III) wymaga teraz jawnego rozstrzygnięcia
# każdej z 5 ról zespołu (SD/PP/QA/QL/CE) - przypisanej i podpisanej osoby
# albo jawnego "Nie dotyczy" (patrz PackagingSignatureGatingTests). Testy,
# które tylko sprawdzają resztę przepływu (nie samo bramkowanie podpisów),
# oznaczają wszystkie role jako "nie dotyczy", żeby "complete" przeszło.
# Dwutorowo, bo pole osoby czyta się inaczej w zależności od tego, czy jest
# zablokowane dla zalogowanego działu (patrz _lock_team_fields_to_department):
# - pole NIE zablokowane (własny dział albo admin) czyta wartość wprost z
#   POST - stąd _PACKAGING_ALL_NA w danych POST;
# - pole zablokowane (inny dział) IGNORUJE POST i bierze initial formularza,
#   które z kolei pochodzi z produkcji (patrz ChecklistAfterPackagingForm.
#   __init__) - stąd _mark_packaging_na() na modelu PRZED zbudowaniem
#   formularza (czyli przed wysłaniem żądania POST).
_PACKAGING_ALL_NA = {
    'person_sd': 'na', 'person_pp': 'na', 'person_qa': 'na', 'person_ql': 'na', 'person_ce': 'na',
}


def _mark_packaging_na(prod):
    FirstProduction.objects.filter(pk=prod.pk).update(
        pkg_na_sd=True, pkg_na_pp=True, pkg_na_qa=True, pkg_na_ql=True, pkg_na_ce=True,
        person_sd=None, person_pp=None, person_qa=None, person_ql=None, person_ce=None,
    )
    prod.refresh_from_db()


class FirstProductionFormRequiredFieldsTests(TestCase):
    """Pola "Szczegółowe informacje"/"Numery" (poza krótkim tekstem materiału)
    są opcjonalne dla każdego działu i każdego zakresu produkcji - produkcję
    można zapisać z niekompletnymi danymi i uzupełnić je później."""

    def setUp(self):
        self.rd = _make_user('rduser', 'RD')
        self.sd = _make_user('sduser', 'SD')

    def test_rd_can_save_with_minimal_data(self):
        self.client.force_login(self.rd)
        resp = self.client.post('/nowa/', {
            'sap_zlecenie': '1', 'sap_material': '2', 'product_name': 'X', 'scope': 'full',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        self.assertTrue(FirstProduction.objects.filter(sap_zlecenie='1').exists())

    def test_other_department_fields_stay_optional(self):
        # 'zmiany' jest obowiązkowe dla SD (patrz ZmianyRequiredTests) - tutaj
        # chodzi o pozostałe pola, więc dosyłamy je razem z resztą.
        self.client.force_login(self.sd)
        resp = self.client.post('/nowa/', {
            'sap_zlecenie': '1', 'sap_material': '2', 'product_name': 'X', 'scope': 'full',
            'zmiany': '1 zmiana',
        })
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(FirstProduction.objects.filter(sap_zlecenie='1').exists())

    def test_packaging_only_does_not_require_fert_or_recipe(self):
        self.client.force_login(self.sd)
        resp = self.client.post('/nowa/', {
            'sap_zlecenie': '1', 'sap_material': '2', 'product_name': 'X', 'scope': 'packaging',
            'zmiany': '1 zmiana',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        self.assertTrue(FirstProduction.objects.filter(sap_zlecenie='1').exists())

    def test_sensory_only_does_not_require_recipe(self):
        self.client.force_login(self.sd)
        resp = self.client.post('/nowa/', {
            'sap_zlecenie': '1', 'sap_material': '2', 'product_name': 'X', 'scope': 'sensory',
            'zmiany': '1 zmiana',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        self.assertTrue(FirstProduction.objects.filter(sap_zlecenie='1').exists())


class ScopeRoutingAndLinkingTests(TestCase):
    """Produkcje 'tylko pakowanie' pomijają etap sensoryczny; produkcje 'tylko
    sensoryka' mogą powiązać się ze zleceniem pakowania po numerze SAP."""

    def setUp(self):
        self.sd = _make_user('sduser', 'SD')
        self.client.force_login(self.sd)
        self.sensory = FirstProduction.objects.create(
            sap_zlecenie='S1', product_name='Sensory', scope='sensory', acceptor=self.sd)
        self.packaging = FirstProduction.objects.create(
            sap_zlecenie='P1', product_name='Packaging', scope='packaging',
            fert_number='F1', recipe='R1', acceptor=self.sd)

    def test_packaging_only_skips_sensory_step(self):
        resp = self.client.get(f'/{self.packaging.pk}/etap2/')
        self.assertRedirects(resp, f'/{self.packaging.pk}/etap2/pakowanie/')

    def test_sensory_only_enters_sensory_step(self):
        resp = self.client.get(f'/{self.sensory.pk}/etap2/')
        self.assertRedirects(resp, f'/{self.sensory.pk}/etap2/sensoryczne/')

    def test_link_is_reciprocal(self):
        # touch the sensory checklist so it exists before linking
        self.client.get(f'/{self.sensory.pk}/etap2/sensoryczne/')
        resp = self.client.post(f'/{self.sensory.pk}/etap2/powiaz-pakowanie/',
                                 {'packaging_production': self.packaging.pk})
        self.assertEqual(resp.status_code, 302)
        self.sensory.refresh_from_db()
        self.packaging.refresh_from_db()
        # Kierunek jest asymetryczny (patrz FirstProduction.linked_production) -
        # tylko pakowanie zapisuje pole u siebie, sensoryka widzi je przez
        # odwrotną relację linked_packaging_set (żeby móc mieć ich wiele).
        self.assertIsNone(self.sensory.linked_production_id)
        self.assertEqual(self.packaging.linked_production_id, self.sensory.pk)
        self.assertIn(self.packaging, self.sensory.linked_packaging_set.all())

        resp = self.client.get(f'/{self.packaging.pk}/etap2/pakowanie/')
        self.assertContains(resp, 'Sensoryka')

    def test_link_copies_shared_data_and_checklist_before(self):
        self.sensory.data_produkcji = date(2026, 6, 1)
        self.sensory.zmiany = '2 zmiany'
        self.sensory.layout = 'L1'
        self.sensory.crm_project_nr = 'CRM1'
        self.sensory.save()
        ChecklistBefore.objects.create(
            production=self.sensory, order_updated_status='tak', pwpr_status='nie',
            additional_samples_status='tak', additional_samples_count='5',
        )

        resp = self.client.post(f'/{self.sensory.pk}/etap2/powiaz-pakowanie/',
                                 {'packaging_production': self.packaging.pk})
        self.assertEqual(resp.status_code, 302)
        self.packaging.refresh_from_db()
        self.assertEqual(self.packaging.data_produkcji, date(2026, 6, 1))
        self.assertEqual(self.packaging.zmiany, '2 zmiany')
        self.assertEqual(self.packaging.layout, 'L1')
        self.assertEqual(self.packaging.crm_project_nr, 'CRM1')

        packaging_cb = self.packaging.checklist_before
        self.assertEqual(packaging_cb.order_updated_status, 'tak')
        self.assertEqual(packaging_cb.pwpr_status, 'nie')
        self.assertEqual(packaging_cb.additional_samples_count, '5')

    def test_completing_linked_packaging_redirects_back_to_sensory(self):
        # Powiąż i wejdź na checklistę pakowania tak, jak robi to przycisk
        # "Pakowanie (powiązane zlecenie)" ze strony produkcji sensorycznej -
        # z parametrem next wskazującym z powrotem na tę stronę.
        self.client.get(f'/{self.sensory.pk}/etap2/sensoryczne/')
        self.client.post(f'/{self.sensory.pk}/etap2/powiaz-pakowanie/',
                          {'packaging_production': self.packaging.pk})
        next_url = f'/{self.sensory.pk}/'
        resp = self.client.get(f'/{self.packaging.pk}/etap2/pakowanie/?next={next_url}')
        self.assertContains(resp, f'value="{next_url}"')

        packaging_items = self.packaging.checklist_after.packaging_items.all()
        _mark_packaging_na(self.packaging)
        resp = self.client.post(f'/{self.packaging.pk}/etap2/pakowanie/', {
            'next': next_url,
            'packaging-TOTAL_FORMS': str(packaging_items.count()),
            'packaging-INITIAL_FORMS': str(packaging_items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(packaging_items)},
            **{f'packaging-{i}-status': 'tak' for i, pi in enumerate(packaging_items)},
            **_PACKAGING_ALL_NA,
            'complete': '1',
        })
        self.assertRedirects(resp, next_url)


class LinkedProductionCorrectionSyncTests(TestCase):
    """Powiązana para sensoryka/pakowanie jest w praktyce jedną produkcją -
    korekta i zwolnienie z jednej strony muszą synchronizować status i
    checklistę drugiej."""

    def setUp(self):
        self.sd = _make_user('sduser', 'SD')
        self.client.force_login(self.sd)
        self.sensory = FirstProduction.objects.create(
            sap_zlecenie='S1', product_name='Sensory', scope='sensory', person_sd=self.sd, acceptor=self.sd)
        self.packaging = FirstProduction.objects.create(
            sap_zlecenie='P1', product_name='Packaging', scope='packaging',
            fert_number='F1', recipe='R1', person_sd=self.sd, acceptor=self.sd)

        self.client.get(f'/{self.sensory.pk}/etap2/sensoryczne/')
        self.client.post(f'/{self.sensory.pk}/etap2/powiaz-pakowanie/',
                          {'packaging_production': self.packaging.pk})

        self.sensory.refresh_from_db()
        sensory_params = self.sensory.checklist_after.sensory_params.all()
        self.client.post(f'/{self.sensory.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            **_formset_status_fields('sensory', sensory_params),
            'next': '1',
        })

        self.client.get(f'/{self.packaging.pk}/etap2/pakowanie/')
        self.packaging.refresh_from_db()
        packaging_items = self.packaging.checklist_after.packaging_items.all()
        _mark_packaging_na(self.packaging)
        self.client.post(f'/{self.packaging.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(packaging_items.count()),
            'packaging-INITIAL_FORMS': str(packaging_items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(packaging_items)},
            **_formset_status_fields('packaging', packaging_items),
            **_PACKAGING_ALL_NA,
            'complete': '1',
        })
        self.sensory.refresh_from_db()
        self.packaging.refresh_from_db()

    def test_correction_from_sensory_targeting_packaging_resets_linked_side(self):
        resp = self.client.post(f'/{self.sensory.pk}/etap3/', {
            'decision': 'correction',
            'correction_comment': 'Zle opakowanie',
            'correction_return_stage': 'packaging',
            'acceptance_signature': '',
        })
        self.assertEqual(resp.status_code, 302)
        self.sensory.refresh_from_db()
        self.packaging.refresh_from_db()
        self.assertEqual(self.sensory.status, 'etap2')
        self.assertEqual(self.packaging.status, 'etap2')
        packaging_ca = self.packaging.checklist_after
        packaging_ca.refresh_from_db()
        self.assertIsNone(packaging_ca.completed_at)
        self.assertTrue(all(pi.status == '' for pi in packaging_ca.packaging_items.all()))

    def test_correction_targeting_packaging_does_not_undo_sensory_completion(self):
        # Bug zgłoszony przez użytkownika: cofnięcie do korekty (z decyzji
        # wysłanej ze strony sensorycznej) etapu pakowania nie powinno
        # zdejmować ukończenia Etapu II ze strony sensorycznej - jej dane
        # się nie zmieniały, więc nie trzeba jej zatwierdzać jeszcze raz.
        self.client.post(f'/{self.sensory.pk}/etap3/', {
            'decision': 'correction',
            'correction_comment': 'Zle opakowanie',
            'correction_return_stage': 'packaging',
            'acceptance_signature': '',
        })
        sensory_ca = self.sensory.checklist_after
        sensory_ca.refresh_from_db()
        self.assertIsNotNone(sensory_ca.completed_at)

    def test_recompleting_packaging_after_correction_reopens_release_button(self):
        self.client.post(f'/{self.sensory.pk}/etap3/', {
            'decision': 'correction',
            'correction_comment': 'Zle opakowanie',
            'correction_return_stage': 'packaging',
            'acceptance_signature': '',
        })
        self.packaging.refresh_from_db()
        packaging_items = self.packaging.checklist_after.packaging_items.all()
        _mark_packaging_na(self.packaging)
        self.client.post(f'/{self.packaging.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(packaging_items.count()),
            'packaging-INITIAL_FORMS': str(packaging_items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(packaging_items)},
            **_formset_status_fields('packaging', packaging_items),
            **_PACKAGING_ALL_NA,
            'complete': '1',
        })
        resp = self.client.get(f'/{self.sensory.pk}/')
        self.assertTrue(resp.context['etap2_ready'])
        self.assertContains(resp, 'Akceptacja SD &amp; Zwolnienie')

    def test_release_from_sensory_does_not_release_linked_packaging(self):
        # Każde powiązane pakowanie jest teraz zwalniane niezależnie (jedna
        # sensoryka może mieć ich wiele - patrz linked_packaging_set) -
        # zwolnienie sensoryki nie zwalnia już automatycznie żadnego z nich.
        resp = self.client.post(f'/{self.sensory.pk}/etap3/', {
            'decision': 'accept',
            'acceptance_signature': '',
        })
        self.assertEqual(resp.status_code, 302)
        self.sensory.refresh_from_db()
        self.packaging.refresh_from_db()
        self.assertEqual(self.sensory.status, 'zwolniona')
        self.assertEqual(self.packaging.status, 'etap2')
        self.assertFalse(self.packaging.checklist_after.final_acceptance)

    def test_release_from_packaging_still_releases_linked_sensory(self):
        # Kierunek pakowanie → sensoryka jest wciąż 1:1 (linked_production
        # żyje po stronie pakowania) i wciąż zwalnia razem, jak dotychczas.
        resp = self.client.post(f'/{self.packaging.pk}/etap3/', {
            'decision': 'accept',
            'acceptance_signature': '',
        })
        self.assertEqual(resp.status_code, 302)
        self.sensory.refresh_from_db()
        self.packaging.refresh_from_db()
        self.assertEqual(self.packaging.status, 'zwolniona')
        self.assertEqual(self.sensory.status, 'zwolniona')
        self.assertTrue(self.sensory.checklist_after.final_acceptance)


class LinkedEtap3GatingTests(TestCase):
    """Etap III jednej strony powiązanej pary jest dostępny tylko wtedy, gdy
    checklista Etapu II OBU stron jest ukończona - to w praktyce jedna
    produkcja, więc nie można zwolnić jednej strony, gdy druga wciąż czeka."""

    def setUp(self):
        self.sd = _make_user('sduser', 'SD')
        self.client.force_login(self.sd)
        self.sensory = FirstProduction.objects.create(
            sap_zlecenie='S1', product_name='Sensory', scope='sensory', person_sd=self.sd, acceptor=self.sd)
        self.packaging = FirstProduction.objects.create(
            sap_zlecenie='P1', product_name='Packaging', scope='packaging',
            fert_number='F1', recipe='R1', person_sd=self.sd, acceptor=self.sd)

        self.client.get(f'/{self.sensory.pk}/etap2/sensoryczne/')
        self.client.post(f'/{self.sensory.pk}/etap2/powiaz-pakowanie/',
                          {'packaging_production': self.packaging.pk})

        # tylko sensoryka jest ukończona - pakowanie jeszcze nie
        self.sensory.refresh_from_db()
        sensory_params = self.sensory.checklist_after.sensory_params.all()
        self.client.post(f'/{self.sensory.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            **_formset_status_fields('sensory', sensory_params),
            'next': '1',
        })
        self.sensory.refresh_from_db()

    def test_etap3_blocked_while_linked_packaging_not_done(self):
        resp = self.client.get(f'/{self.sensory.pk}/')
        self.assertNotContains(resp, 'Akceptacja SD &amp; Zwolnienie')

        resp = self.client.post(f'/{self.sensory.pk}/etap3/', {
            'decision': 'accept', 'acceptance_signature': '',
        })
        self.assertRedirects(resp, f'/{self.sensory.pk}/')
        self.sensory.refresh_from_db()
        self.assertEqual(self.sensory.status, 'etap2')

    def test_etap3_available_once_both_sides_done(self):
        self.client.get(f'/{self.packaging.pk}/etap2/pakowanie/')
        self.packaging.refresh_from_db()
        packaging_items = self.packaging.checklist_after.packaging_items.all()
        _mark_packaging_na(self.packaging)
        self.client.post(f'/{self.packaging.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(packaging_items.count()),
            'packaging-INITIAL_FORMS': str(packaging_items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(packaging_items)},
            **_formset_status_fields('packaging', packaging_items),
            **_PACKAGING_ALL_NA,
            'complete': '1',
        })
        resp = self.client.get(f'/{self.sensory.pk}/')
        self.assertContains(resp, 'Akceptacja SD &amp; Zwolnienie')

        resp = self.client.post(f'/{self.sensory.pk}/etap3/', {
            'decision': 'accept', 'acceptance_signature': '',
        })
        self.assertEqual(resp.status_code, 302)
        self.sensory.refresh_from_db()
        self.assertEqual(self.sensory.status, 'zwolniona')


class LinkedPdfDataTests(TestCase):
    """PDF Etapu II/III dla powiązanej pary sensoryka/pakowanie musi łączyć
    dane z obu produkcji - inaczej strona pakowania nie widziała parametrów
    sensorycznych (i odwrotnie)."""

    def setUp(self):
        self.sd = _make_user('sduser', 'SD')
        self.client.force_login(self.sd)
        self.sensory = FirstProduction.objects.create(
            sap_zlecenie='S1', product_name='Sensory', scope='sensory', acceptor=self.sd)
        self.packaging = FirstProduction.objects.create(
            sap_zlecenie='P1', product_name='Packaging', scope='packaging',
            fert_number='F1', recipe='R1', acceptor=self.sd)
        self.client.get(f'/{self.sensory.pk}/etap2/sensoryczne/')
        self.client.get(f'/{self.packaging.pk}/etap2/pakowanie/')
        self.client.post(f'/{self.sensory.pk}/etap2/powiaz-pakowanie/',
                          {'packaging_production': self.packaging.pk})

    def test_packaging_side_pdf_data_includes_linked_sensory_params(self):
        from .pdf_views import _linked_checklist_data
        self.packaging.refresh_from_db()
        data = _linked_checklist_data(self.packaging)
        self.assertGreater(len(data['sensory']), 0)
        self.assertGreater(len(data['packaging']), 0)

    def test_pdf_data_merges_photos_from_both_sides(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .pdf_views import _linked_checklist_data
        self.sensory.refresh_from_db()
        self.packaging.refresh_from_db()
        self.sensory.checklist_after.photo_1 = SimpleUploadedFile('a.jpg', b'fake-sensory-photo')
        self.sensory.checklist_after.save()
        self.packaging.checklist_after.photo_1 = SimpleUploadedFile('b.jpg', b'fake-packaging-photo')
        self.packaging.checklist_after.save()

        data = _linked_checklist_data(self.packaging)
        self.assertEqual(len(data['photo_uris']), 2)

    def test_sensory_side_pdf_data_includes_linked_packaging_items(self):
        from .pdf_views import _linked_checklist_data
        self.sensory.refresh_from_db()
        data = _linked_checklist_data(self.sensory)
        self.assertGreater(len(data['sensory']), 0)
        self.assertGreater(len(data['packaging']), 0)


class TeamPhotoTests(TestCase):
    """Cały zespół podpisuje się odręcznie (canvas) na Etapie II - poza
    Sprzedażą Lubeck, która dokumentuje obecność zdjęciem (dodawanym w
    Etapie II, pokazywanym w PDF i dołączanym do maili procesowych)."""

    def setUp(self):
        self.sd = _make_user('sduser', 'SD')
        self.client.force_login(self.sd)
        self.rd = _make_user('rduser', 'RD')
        self.sl = _make_user('sluser', 'SL')
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full', person_rd=self.rd, person_sl=self.sl,
            acceptor=self.sd)

    def test_sensory_form_has_multipart_encoding(self):
        # Pole zdjęcia Sprzedaży Lubeck jest plikiem - bez
        # enctype="multipart/form-data" przeglądarka po cichu nie wysyła go
        # w ogóle (patrz analogiczny bug naprawiony wcześniej w formularzu
        # akceptacji Etapu III).
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.assertContains(resp, 'enctype="multipart/form-data"')

    def test_sensory_page_shows_canvas_signature_for_regular_department(self):
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.assertContains(resp, 'team-sig-canvas')
        self.assertContains(resp, 'R&amp;D')

    def test_uploading_sl_photo_saves_it(self):
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.prod.refresh_from_db()
        sensory_params = self.prod.checklist_after.sensory_params.all()
        photo = SimpleUploadedFile('sl.png', _1PX_PNG, content_type='image/png')
        self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            'photo_sl': photo,
            'save': '1',
        })
        ca = self.prod.checklist_after
        ca.refresh_from_db()
        self.assertTrue(ca.photo_sl)

    def test_uploading_rd_signature_saves_it_not_as_photo(self):
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.prod.refresh_from_db()
        sensory_params = self.prod.checklist_after.sensory_params.all()
        # Podpis danej roli może złożyć tylko osoba faktycznie przypisana do
        # niej w zespole (patrz _lock_sig_fields_to_person w views.py) -
        # person_rd tej produkcji to self.rd, więc to on musi być zalogowany.
        self.client.force_login(self.rd)
        self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            'sig_rd': 'data:image/png;base64,fakesignature',
            'save': '1',
        })
        ca = self.prod.checklist_after
        ca.refresh_from_db()
        self.assertEqual(ca.sig_rd, 'data:image/png;base64,fakesignature')
        self.assertFalse(hasattr(ca, 'photo_rd'))

    def test_pdf_data_merges_signatures_and_sl_photo_from_both_sides(self):
        sensory = FirstProduction.objects.create(
            sap_zlecenie='S1', product_name='Sensory', scope='sensory', person_rd=self.rd)
        sd2 = _make_user('sduser2', 'SD')
        packaging = FirstProduction.objects.create(
            sap_zlecenie='P1', product_name='Packaging', scope='packaging',
            fert_number='F1', recipe='R1')
        self.client.get(f'/{sensory.pk}/etap2/sensoryczne/')
        self.client.get(f'/{packaging.pk}/etap2/pakowanie/')
        self.client.post(f'/{sensory.pk}/etap2/powiaz-pakowanie/',
                          {'packaging_production': packaging.pk})
        # person_sd/person_sl ustawieni PO powiązaniu - łączenie kopiuje
        # wspólne dane zespołu ze strony sensorycznej na pakowanie
        # (_copy_shared_production_data), więc ustawienie przed powiązaniem
        # zostałoby nadpisane.
        packaging.refresh_from_db()
        packaging.person_sd = sd2
        packaging.person_sl = self.sl
        packaging.save(update_fields=['person_sd', 'person_sl'])
        sensory.refresh_from_db()

        sensory.checklist_after.sig_rd = 'data:image/png;base64,fakesig'
        sensory.checklist_after.save()
        packaging.checklist_after.sig_sd = 'data:image/png;base64,fakesig2'
        packaging.checklist_after.photo_sl = SimpleUploadedFile('sl.png', _1PX_PNG, content_type='image/png')
        packaging.checklist_after.save()

        from .pdf_views import _linked_checklist_data
        data = _linked_checklist_data(packaging)
        self.assertEqual(len(data['team_signatures']), 2)
        self.assertIsNotNone(data['sl_photo'])
        self.assertIsNotNone(data['sl_photo_attachment'])

    def test_sensory_accepted_email_attaches_sl_photo_not_signatures(self):
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.prod.refresh_from_db()
        sensory_params = self.prod.checklist_after.sensory_params.all()
        photo = SimpleUploadedFile('sl.png', _1PX_PNG, content_type='image/png')
        self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            **_formset_status_fields('sensory', sensory_params),
            'person_rd': str(self.rd.pk),
            'person_sl': str(self.sl.pk),
            'sig_rd': 'data:image/png;base64,fakesignature',
            'photo_sl': photo,
            'next': '1',
        })
        accepted_mail = next(m for m in mail.outbox if 'Sensoryka zaakceptowana' in m.subject)
        attachment_names = [a[0] for a in accepted_mail.attachments]
        self.assertTrue(any(name.startswith('Sprzedaz_Lubeck_') for name in attachment_names))
        self.assertEqual(len(attachment_names), 1)

    def test_notification_failure_does_not_500_checklist_is_still_saved(self):
        # Błąd przygotowania/wysyłki maila procesowego (np. chwilowy problem
        # z załącznikiem albo dostawcą poczty) nie może zablokować zapisu
        # checklisty - wcześniej _send_sensory_accepted_email() był wołany
        # bez zabezpieczenia, więc każdy wyjątek w tej fazie kończył się
        # błędem 500, mimo że dane były już poprawnie zapisane w bazie.
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.prod.refresh_from_db()
        sensory_params = self.prod.checklist_after.sensory_params.all()
        data = {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            **_formset_status_fields('sensory', sensory_params),
            'sig_rd': 'data:image/png;base64,fakesignature',
            'next': '1',
        }
        # Podpis RD może złożyć tylko osoba przypisana do tej roli
        # (person_rd = self.rd, patrz _lock_sig_fields_to_person w views.py).
        self.client.force_login(self.rd)
        with mock.patch('productions.views._send_sensory_accepted_email',
                         side_effect=RuntimeError('boom')):
            resp = self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', data)
        self.assertEqual(resp.status_code, 302)
        ca = self.prod.checklist_after
        ca.refresh_from_db()
        self.assertEqual(ca.sig_rd, 'data:image/png;base64,fakesignature')

    def test_email_log_recipient_field_is_not_length_limited(self):
        # Prawdziwa przyczyna błędu 500 przy w pełni obsadzonym zespole: przy
        # produkcji z osobą przypisaną do każdej roli + stałą pulą adresów
        # (management → adresy email) połączona lista adresatów
        # (', '.join(recipients)) łatwo przekracza 200 znaków. Na Postgresie
        # (produkcja) EmailLog.recipient jako CharField(max_length=200)
        # rzucał StringDataRightTruncation - na SQLite (testy/lokalnie) długość
        # nie jest egzekwowana, więc błąd nie było widać lokalnie. Pole musi
        # być bez limitu (TextField), inaczej regresja przejdzie testy mimo
        # błędu na produkcji.
        field = EmailLog._meta.get_field('recipient')
        self.assertIsNone(field.max_length)
        long_recipient_list = ', '.join(f'osoba{i}@example.com' for i in range(20))
        self.assertGreater(len(long_recipient_list), 200)
        log = EmailLog.objects.create(recipient=long_recipient_list, subject='X', body='Y')
        log.refresh_from_db()
        self.assertEqual(log.recipient, long_recipient_list)

    def test_sprzedaz_lubeck_department_selectable_and_recipient(self):
        # SL jest wybierana na checkliście sensoryki (przez dział SD), nie
        # przy tworzeniu produkcji.
        sl_user = _make_user('sluser2', 'SL', email='sl2@example.com')
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.assertContains(resp, 'Sluser2 SL')

        prod = FirstProduction.objects.create(
            sap_zlecenie='2', product_name='Y', scope='full', person_sl=sl_user)
        from .views import _production_team_recipients
        self.assertIn('sl2@example.com', _production_team_recipients(prod))


class SapPrefillDedupeTests(TestCase):
    """AI-odczytane zlecenie SAP, które już jest w systemie, nie jest dodawane
    drugi raz."""

    def setUp(self):
        self.user = _make_user('rduser', 'RD')
        self.client.force_login(self.user)
        FirstProduction.objects.create(sap_zlecenie='11111111', product_name='Existing')

    def test_existing_sap_zlecenie_is_skipped(self):
        resp = self.client.post(
            '/api/prefill-sap/',
            data=json.dumps([
                {'sap_zlecenie': '11111111', 'sap_material': '', 'product_name': 'dup', 'data_produkcji': ''},
                {'sap_zlecenie': '22222222', 'sap_material': '', 'product_name': 'new', 'data_produkcji': ''},
            ]),
            content_type='application/json',
        )
        data = json.loads(resp.content)
        self.assertTrue(data['ok'])
        self.assertEqual(data['created'], 1)
        self.assertIn('11111111', data['skipped_existing'])
        self.assertEqual(FirstProduction.objects.filter(sap_zlecenie='11111111').count(), 1)
        self.assertEqual(FirstProduction.objects.filter(sap_zlecenie='22222222').count(), 1)


class ReleaseDecisionWorkflowTests(TestCase):
    """Etap III: Akceptacja / Akceptacja warunkowa / Do korekty."""

    def setUp(self):
        self.sd = _make_user('sduser', 'SD')
        self.rd = _make_user('rduser_release', 'RD')
        self.client.force_login(self.sd)
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='11111111', sap_material='2222', product_name='Test', scope='full',
            person_sd=self.sd, acceptor=self.sd)
        # drive through etap1 + etap2 to reach a completed checklist_after -
        # zatwierdzenie Etapu II jest dostępne tylko dla R&D (patrz
        # _can_accept_etap2), więc na chwilę logujemy się jako R&D. Wszystkie
        # pola Tak/Nie/Nie dotyczy muszą być wypełnione, żeby dało się
        # zatwierdzić (patrz item #4) - w realnym procesie wypełniłyby je
        # poszczególne działy, tutaj od razu zakładamy komplet.
        _create_full_checklist_before(self.prod)
        self.client.force_login(self.rd)
        self.client.post(f'/{self.prod.pk}/etap1/', {'complete': '1', **_FULL_CHECKLIST_BEFORE_STATUS})
        self.client.force_login(self.sd)
        ca_url_sensory = f'/{self.prod.pk}/etap2/sensoryczne/'
        self.client.get(ca_url_sensory)
        self.prod.refresh_from_db()
        sensory_params = self.prod.checklist_after.sensory_params.all()
        self.client.post(ca_url_sensory, {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            **_formset_status_fields('sensory', sensory_params),
            'person_sd': str(self.sd.pk),
            'next': '1',
        })
        packaging_items = self.prod.checklist_after.packaging_items.all()
        _mark_packaging_na(self.prod)
        self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(packaging_items.count()),
            'packaging-INITIAL_FORMS': str(packaging_items.count()),
            **_formset_status_fields('packaging', packaging_items),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(packaging_items)},
            'umk_count': '42',
            **_PACKAGING_ALL_NA,
            'complete': '1',
        })
        self.prod.refresh_from_db()

    def test_correction_resets_checklist_and_notifies_without_releasing(self):
        resp = self.client.post(f'/{self.prod.pk}/etap3/', {
            'decision': 'correction',
            'correction_comment': 'Zla etykieta',
            'correction_return_stage': 'packaging',
            'acceptance_signature': '',
        })
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.status, 'etap2')
        ca = self.prod.checklist_after
        ca.refresh_from_db()
        self.assertIsNone(ca.completed_at)
        self.assertTrue(all(pi.status == '' for pi in ca.packaging_items.all()))
        correction_log = EmailLog.objects.filter(production=self.prod, subject__icontains='korekty').last()
        self.assertIsNotNone(correction_log)
        self.assertIn('Zla etykieta', correction_log.body)

    def test_accept_releases_and_email_has_umk_and_material(self):
        # Liczba UMK (42) została ustawiona w Etapie II (pakowanie) w setUp -
        # Etap III już nie pyta o nią, ale wartość powinna przejść do maila.
        resp = self.client.post(f'/{self.prod.pk}/etap3/', {
            'decision': 'accept',
            'acceptance_signature': '',
        })
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.status, 'zwolniona')
        release_log = EmailLog.objects.filter(production=self.prod, subject__icontains='Zwolniona').last()
        self.assertIsNotNone(release_log)
        self.assertIn('42', release_log.body)
        self.assertIn(self.prod.sap_material, release_log.body)

    def test_release_form_has_multipart_encoding(self):
        # Formularz ma pola do wgrywania zdjęć (photo_1..4) - bez
        # enctype="multipart/form-data" na <form> przeglądarka wysyła je jako
        # application/x-www-form-urlencoded, w którym pliki są po cichu
        # ignorowane (bez błędu!), więc zdjęcie nigdy nie trafia do serwera,
        # mimo że resztę formularza (decyzję SD) zapisuje bez problemu.
        # Test klienta Django wysyła multipart niezależnie od atrybutu
        # <form> w HTML, więc tego typu regresji nie wykryją testy samego
        # POST-a - trzeba sprawdzić samo wyrenderowane HTML.
        resp = self.client.get(f'/{self.prod.pk}/etap3/')
        self.assertContains(resp, 'enctype="multipart/form-data"')

    def test_accept_with_photo_attaches_it_to_release_email(self):
        # Zdjęcia w PDF są zmniejszone do layoutu strony - w mailu o
        # zwolnieniu mają być też jako osobne pliki w pełnej rozdzielczości.
        photo = SimpleUploadedFile('a.png', _1PX_PNG, content_type='image/png')
        resp = self.client.post(f'/{self.prod.pk}/etap3/', {
            'decision': 'accept',
            'acceptance_signature': '',
            'photo_1': photo,
        })
        self.assertEqual(resp.status_code, 302)
        release_mail = next(m for m in mail.outbox if 'Zwolniona' in m.subject)
        attachment_names = [a[0] for a in release_mail.attachments]
        self.assertTrue(any(name.startswith('Zdjecie_1_') and name.endswith('.png')
                             for name in attachment_names))

    def test_uploaded_photo_is_reachable_over_http_even_with_debug_off(self):
        # Bez własnego routingu dla MEDIA_URL, django.conf.urls.static.static()
        # jest no-opem gdy DEBUG=False (produkcja na Azure) - zdjęcie fizycznie
        # istnieje na dysku, ale strona/mail linkują do adresu, który wtedy
        # zwraca 404.
        photo = SimpleUploadedFile('a.png', _1PX_PNG, content_type='image/png')
        self.client.post(f'/{self.prod.pk}/etap3/', {
            'decision': 'accept',
            'acceptance_signature': '',
            'photo_1': photo,
        })
        ca = self.prod.checklist_after
        ca.refresh_from_db()
        with override_settings(DEBUG=False):
            resp = self.client.get(ca.photo_1.url)
        self.assertEqual(resp.status_code, 200)

    def test_released_production_shows_readonly_photo_gallery(self):
        # Zdjęcia są wpisywane wyłącznie w formularzu Etapu III (akceptacja)
        # - strona produkcji ma pokazywać wyłącznie podgląd tego, co tam
        # zapisano, bez osobnej możliwości dodania/podmiany zdjęcia gdzie
        # indziej.
        photo = SimpleUploadedFile('a.png', _1PX_PNG, content_type='image/png')
        self.client.post(f'/{self.prod.pk}/etap3/', {
            'decision': 'accept',
            'acceptance_signature': '',
            'photo_1': photo,
        })
        resp = self.client.get(f'/{self.prod.pk}/')
        self.assertContains(resp, 'Zdjęcia (1)')
        self.assertContains(resp, 'id="galeria-zdjec"')
        self.assertNotContains(resp, 'Wybierz plik')

    def test_conditional_requires_comment(self):
        resp = self.client.post(f'/{self.prod.pk}/etap3/', {
            'decision': 'conditional',
            'acceptance_signature': '',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIn('conditional_comment', resp.context['form'].errors)

    def test_no_separate_packaging_accepted_email(self):
        self.assertEqual(
            EmailLog.objects.filter(production=self.prod, subject__icontains='Pakowanie zaakceptowane').count(),
            0,
        )

    def test_etap3_form_has_no_umk_count_input(self):
        resp = self.client.get(f'/{self.prod.pk}/etap3/')
        self.assertNotIn('umk_count', resp.context['form'].fields)
        self.assertContains(resp, '42')  # wartość z Etapu II jest tylko wyświetlana

    def test_umk_count_is_pulled_from_etap1_additional_samples(self):
        prod = FirstProduction.objects.create(
            sap_zlecenie='33333333', sap_material='4444', product_name='Test2', scope='full',
            person_sd=self.sd)
        # "Dodatkowe próbki" to wiersz działu SD - SD zapisuje go roboczo
        # jako pierwszy, potem R&D zatwierdza Etap II (patrz
        # _can_accept_etap2); disabled=True na polach SD w formularzu R&D
        # zachowuje już zapisaną wartość (nie wymaga ponownego wysłania).
        self.client.post(f'/{prod.pk}/etap1/', {
            'additional_samples_status': 'tak',
            'additional_samples_count': '7',
            'save': '1',
        })
        # Pozostałe wiersze należą do innych działów (zablokowane dla SD/R&D
        # przez _lock_checklist_before_rows_to_department) - w realnym
        # procesie każdy dział wypełniłby swój wiersz osobno; tutaj
        # ustawiamy je bezpośrednio, żeby R&D mogło zatwierdzić Etap II
        # (wymaga teraz wypełnienia wszystkich pól, patrz item #4).
        cb = prod.checklist_before
        for field, value in _FULL_CHECKLIST_BEFORE_STATUS.items():
            if field == 'packaging_line':
                continue  # żyje na FirstProduction, nie na cb (patrz niżej)
            setattr(cb, field, value)
        cb.save()
        prod.packaging_line = _FULL_CHECKLIST_BEFORE_STATUS['packaging_line']
        prod.save(update_fields=['packaging_line'])
        self.client.force_login(self.rd)
        self.client.post(f'/{prod.pk}/etap1/', {'complete': '1'})
        self.client.force_login(self.sd)
        self.client.get(f'/{prod.pk}/etap2/sensoryczne/')
        prod.refresh_from_db()
        self.assertEqual(prod.checklist_after.umk_count, '7')


class PackagingLineEtap1Tests(TestCase):
    """Linia pakująca (FirstProduction.packaging_line) jest wpisywana w
    checkliście przed produkcją (Etap II, URL /etap1/) wyłącznie przez SC i
    wymagana do zatwierdzenia tego etapu - w checkliście sensorycznej/
    pakowania (Etap III) jest już tylko wyświetlana, nie do edycji."""

    def setUp(self):
        self.sc = _make_user('scuser', 'SC')
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='55555555', sap_material='6666', product_name='Test3', scope='full')

    def test_sc_saves_packaging_line_on_production(self):
        self.client.force_login(self.sc)
        self.client.post(f'/{self.prod.pk}/etap1/', {'packaging_line': 'L3'})
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.packaging_line, 'L3')

    def test_non_sc_cannot_edit_packaging_line(self):
        self.prod.packaging_line = 'L9'
        self.prod.save(update_fields=['packaging_line'])
        sd = _make_user('plsduser', 'SD')
        self.client.force_login(sd)
        resp = self.client.get(f'/{self.prod.pk}/etap1/')
        self.assertTrue(resp.context['form'].fields['packaging_line'].disabled)
        self.client.post(f'/{self.prod.pk}/etap1/', {'packaging_line': 'L3'})
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.packaging_line, 'L9')  # niezmieniona - pole zablokowane

    def test_complete_blocked_without_packaging_line(self):
        _create_full_checklist_before(self.prod, packaging_line='')
        rd = _make_user('plrduser', 'RD')
        self.client.force_login(rd)
        resp = self.client.post(f'/{self.prod.pk}/etap1/', {
            'complete': '1', **{**_FULL_CHECKLIST_BEFORE_STATUS, 'packaging_line': ''},
        })
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertNotEqual(self.prod.status, 'etap1')

    def test_etap2_sensory_form_has_no_packaging_line_input(self):
        self.client.force_login(self.sc)
        self.client.post(f'/{self.prod.pk}/etap1/', {'packaging_line': 'L3'})
        # SC uzupełnia linię pakującą, ale nie należy do zespołu sensoryki
        # (patrz _can_view_sensory_checklist) - do podglądu checklisty
        # logujemy się jako SD.
        self.client.force_login(_make_user('plsdviewer', 'SD'))
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.assertNotIn('packaging_line', resp.context['form'].fields)
        self.assertContains(resp, 'L3')  # wyświetlana, nie do edycji


class SapPrefillScopeTests(TestCase):
    """Wiersz z importu masowego może dostać zakres (scope) per wiersz;
    5-cyfrowy numer materiału domyślnie sugeruje 'tylko pakowanie'."""

    def setUp(self):
        self.user = _make_user('rduser', 'RD')
        self.client.force_login(self.user)

    def test_default_scope_heuristic(self):
        from .views import _default_scope_for_material
        self.assertEqual(_default_scope_for_material('12345'), 'packaging')
        self.assertEqual(_default_scope_for_material('1234'), 'full')
        self.assertEqual(_default_scope_for_material('123456'), 'full')
        self.assertEqual(_default_scope_for_material(''), 'full')
        self.assertEqual(_default_scope_for_material('12A45'), 'full')

    def test_prefill_respects_scope_per_row(self):
        resp = self.client.post(
            '/api/prefill-sap/',
            data=json.dumps([
                {'sap_zlecenie': '1', 'sap_material': '12345', 'product_name': 'pack', 'scope': 'packaging'},
                {'sap_zlecenie': '2', 'sap_material': '999', 'product_name': 'full', 'scope': 'full'},
            ]),
            content_type='application/json',
        )
        data = json.loads(resp.content)
        self.assertTrue(data['ok'])
        self.assertEqual(FirstProduction.objects.get(sap_zlecenie='1').scope, 'packaging')
        self.assertEqual(FirstProduction.objects.get(sap_zlecenie='2').scope, 'full')

    def test_prefill_falls_back_to_full_on_invalid_scope(self):
        resp = self.client.post(
            '/api/prefill-sap/',
            data=json.dumps([
                {'sap_zlecenie': '3', 'sap_material': '1', 'product_name': 'x', 'scope': 'bogus'},
            ]),
            content_type='application/json',
        )
        self.assertTrue(json.loads(resp.content)['ok'])
        self.assertEqual(FirstProduction.objects.get(sap_zlecenie='3').scope, 'full')


class UserFormAndBulkImportTests(TestCase):
    """Formularz użytkownika: scalone imię i nazwisko, brak telefonu, oraz
    masowy import z pliku Excel."""

    def setUp(self):
        self.admin = _make_user('admin', 'SD')
        self.admin.is_staff = True
        self.admin.save()
        self.client.force_login(self.admin)

    def test_create_user_splits_full_name(self):
        resp = self.client.post('/uzytkownicy/nowy/', {
            'full_name': 'Anna Maria Kowalska',
            'email': 'anna@example.com',
            'department': 'QA',
            'chip_number': '11111',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        user = User.objects.get(email='anna@example.com')
        self.assertEqual(user.first_name, 'Anna Maria')
        self.assertEqual(user.last_name, 'Kowalska')

    def test_user_form_has_no_phone_field(self):
        resp = self.client.get('/uzytkownicy/nowy/')
        self.assertNotContains(resp, 'name="phone"')

    def test_create_user_accepts_single_word_name(self):
        resp = self.client.post('/uzytkownicy/nowy/', {
            'full_name': 'Prince',
            'email': 'prince@example.com',
            'department': 'QA',
            'chip_number': '22222',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        user = User.objects.get(email='prince@example.com')
        self.assertEqual(user.first_name, 'Prince')
        self.assertEqual(user.last_name, '')

    def test_create_user_without_email_derives_username_from_name(self):
        resp = self.client.post('/uzytkownicy/nowy/', {
            'full_name': 'Jan Kowalski',
            'email': '',
            'department': 'QA',
            'chip_number': '33333',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        user = User.objects.get(username='jan.kowalski')
        self.assertEqual(user.email, '')
        self.assertEqual(user.first_name, 'Jan')

    def test_two_users_without_email_do_not_collide_on_uniqueness_check(self):
        for chip in ('44444', '55555'):
            resp = self.client.post('/uzytkownicy/nowy/', {
                'full_name': 'Adam Nowak', 'email': '', 'department': 'QA', 'chip_number': chip,
            })
            self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        usernames = set(User.objects.filter(first_name='Adam', last_name='Nowak').values_list('username', flat=True))
        self.assertEqual(usernames, {'adam.nowak', 'adam.nowak1'})

    def test_edit_form_still_requires_email(self):
        resp = self.client.get('/uzytkownicy/nowy/')
        self.assertNotContains(resp, 'Email służbowy *')
        user = User.objects.create_user(username='existing', first_name='Existing', last_name='User')
        resp = self.client.get(f'/uzytkownicy/{user.pk}/edytuj/')
        self.assertContains(resp, 'Email służbowy *')

    def test_bulk_import_creates_users_and_reports_errors(self):
        import openpyxl
        from io import BytesIO
        from django.core.files.uploadedfile import SimpleUploadedFile

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Imię i nazwisko', 'Email', 'Dział', 'Numer chip'])
        ws.append(['Jan Kowalski', 'jan.k@example.com', 'R&D', 4821])
        ws.append(['Ewa Nowak', 'ewa.n@example.com', 'PP', '04822'])
        ws.append(['Zły Wiersz', 'zly@example.com', 'NieistniejacyDzial', '04823'])
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)

        upload = SimpleUploadedFile('users.xlsx', buf.read(),
                                    content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        resp = self.client.post('/uzytkownicy/import/', {'excel_file': upload})
        self.assertEqual(resp.status_code, 200)
        results = resp.context['results']
        self.assertEqual(len(results['created']), 2)
        self.assertEqual(len(results['errors']), 1)

        jan = User.objects.get(email='jan.k@example.com')
        self.assertEqual(jan.first_name, 'Jan')
        self.assertEqual(jan.last_name, 'Kowalski')
        self.assertEqual(jan.profile.chip_number, '04821')  # zero-padded back from the float 4821.0
        self.assertEqual(jan.profile.department, 'RD')

        ewa = User.objects.get(email='ewa.n@example.com')
        self.assertEqual(ewa.profile.department, 'PP')

    @staticmethod
    def _make_upload(rows):
        import openpyxl
        from io import BytesIO
        from django.core.files.uploadedfile import SimpleUploadedFile

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Imię i nazwisko', 'Email', 'Dział', 'Numer chip'])
        for row in rows:
            ws.append(row)
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        return SimpleUploadedFile(
            'users.xlsx', buf.read(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

    def test_bulk_import_rerun_updates_existing_user_instead_of_erroring(self):
        upload1 = self._make_upload([['Jan Kowalski', 'jan.k@example.com', 'RD', '04821']])
        self.client.post('/uzytkownicy/import/', {'excel_file': upload1})
        jan = User.objects.get(email='jan.k@example.com')
        self.assertEqual(jan.profile.chip_number, '04821')

        upload2 = self._make_upload([['Jan Kowalski', 'jan.k@example.com', 'QA', '05555']])
        resp = self.client.post('/uzytkownicy/import/', {'excel_file': upload2})
        results = resp.context['results']
        self.assertEqual(len(results['created']), 0)
        self.assertEqual(len(results['updated']), 1)
        self.assertEqual(len(results['errors']), 0)
        self.assertEqual(User.objects.filter(email='jan.k@example.com').count(), 1)
        jan.refresh_from_db()
        self.assertEqual(jan.profile.department, 'QA')
        self.assertEqual(jan.profile.chip_number, '05555')

    def test_bulk_import_update_handles_legacy_user_without_profile(self):
        # Konta z czasu przed dodaniem modelu UserProfile (albo z innego
        # powodu bez profilu) nie mogą wywalać importu błędem
        # RelatedObjectDoesNotExist przy próbie ich zaktualizowania.
        legacy = User.objects.create_user(
            username='legacy', email='legacy@example.com',
            first_name='Legacy', last_name='User')
        UserProfile.objects.filter(user=legacy).delete()

        upload = self._make_upload([['Legacy User', 'legacy@example.com', 'QA', '09999']])
        resp = self.client.post('/uzytkownicy/import/', {'excel_file': upload})
        results = resp.context['results']
        self.assertEqual(len(results['updated']), 1)
        self.assertEqual(len(results['errors']), 0)
        legacy.refresh_from_db()
        self.assertEqual(legacy.profile.department, 'QA')
        self.assertEqual(legacy.profile.chip_number, '09999')

    def test_bulk_import_allows_blank_chip_number(self):
        upload = self._make_upload([['Ola Bez Chipu', 'ola@example.com', 'QA', '']])
        resp = self.client.post('/uzytkownicy/import/', {'excel_file': upload})
        results = resp.context['results']
        self.assertEqual(len(results['created']), 1)
        self.assertEqual(len(results['errors']), 0)
        ola = User.objects.get(email='ola@example.com')
        self.assertEqual(ola.profile.chip_number, '')
        self.assertFalse(ola.has_usable_password())


class AdminUserPasswordLinkTests(TestCase):
    """Logowanie jest login+hasło - w panelu /admin/ pole/ikona do zmiany
    hasła Django ma być widoczna jak w standardowym UserAdmin (to już jest
    prawdziwe hasło logowania, nie rozjeżdża się już z niczym)."""

    def setUp(self):
        self.superuser = User.objects.create_superuser('root', 'root@example.com', 'x')
        self.client.force_login(self.superuser)

    def test_change_form_has_password_field_and_link(self):
        target = _make_user('someone', 'QA')
        resp = self.client.get(f'/admin/auth/user/{target.pk}/change/')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id_password')


class UserDeleteTests(TestCase):
    """Usuwanie kont: tylko admin, nigdy własne konto."""

    def setUp(self):
        self.admin = _make_user('admin', 'SD')
        self.admin.is_staff = True
        self.admin.save()
        self.other = _make_user('other', 'QA')

    def test_staff_can_delete_other_user(self):
        self.client.force_login(self.admin)
        resp = self.client.post(f'/uzytkownicy/{self.other.pk}/usun/')
        self.assertRedirects(resp, '/uzytkownicy/')
        self.assertFalse(User.objects.filter(pk=self.other.pk).exists())

    def test_staff_cannot_delete_own_account(self):
        self.client.force_login(self.admin)
        resp = self.client.post(f'/uzytkownicy/{self.admin.pk}/usun/')
        self.assertRedirects(resp, '/uzytkownicy/')
        self.assertTrue(User.objects.filter(pk=self.admin.pk).exists())

    def test_non_staff_cannot_delete_user(self):
        # /uzytkownicy/ samo w sobie jest teraz dostępne tylko dla roli Admin
        # (is_staff) - więc dla użytkownika spoza tej roli przekierowanie z
        # usuwania konta samo dalej przekierowuje (do dashboardu), stąd
        # target_status_code=302 zamiast domyślnego 200.
        self.client.force_login(self.other)
        resp = self.client.post(f'/uzytkownicy/{self.admin.pk}/usun/')
        self.assertRedirects(resp, '/uzytkownicy/', target_status_code=302)
        self.assertTrue(User.objects.filter(pk=self.admin.pk).exists())

    def test_user_list_has_login_column(self):
        # Login jest teraz potrzebny do logowania (login+hasło), więc ma być
        # widoczny w panelu użytkowników.
        self.client.force_login(self.admin)
        resp = self.client.get('/uzytkownicy/')
        self.assertContains(resp, '<th>Login</th>')
        self.assertContains(resp, self.admin.username)

    def test_non_admin_cannot_reach_user_panel_views(self):
        # "Osoby"/Użytkownicy jest dostępne tylko dla roli Admin (is_staff) -
        # dla każdego innego użytkownika każdy widok panelu ma przekierować,
        # a nie zwrócić 200.
        self.client.force_login(self.other)
        for path in (
            '/uzytkownicy/',
            '/uzytkownicy/nowy/',
            f'/uzytkownicy/{self.admin.pk}/edytuj/',
            f'/uzytkownicy/{self.admin.pk}/chip/',
            '/uzytkownicy/import/',
        ):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 302, f'{path} should redirect for non-admin')

    def test_admin_link_hidden_from_nav_for_non_admin(self):
        self.client.force_login(self.other)
        resp = self.client.get('/')
        self.assertNotContains(resp, 'Użytkownicy')

    def test_admin_link_shown_in_nav_for_admin(self):
        self.client.force_login(self.admin)
        resp = self.client.get('/')
        self.assertContains(resp, 'Użytkownicy')


class UsernamePasswordLoginTests(TestCase):
    """Logowanie login + hasło, ustawiane przez użytkownika przy pierwszym
    logowaniu (i ponownie po zresetowaniu przez admina) - taki sam
    dwuetapowy wzorzec jak dawny chip+kod, tylko z prawdziwym hasłem
    Django zamiast drugiego czynnika."""

    def setUp(self):
        cache.clear()
        self.user = _make_user('loginuser', 'QA')
        self.user.set_unusable_password()
        self.user.save()

    def _submit_username(self, username='loginuser'):
        return self.client.post('/login/', {'username': username}, follow=True)

    def test_first_login_prompts_to_set_password(self):
        resp = self._submit_username()
        self.assertContains(resp, 'Nowe hasło')
        self.assertFalse(resp.wsgi_request.user.is_authenticated)

    def test_wrong_username_does_not_start_pending_flow(self):
        resp = self._submit_username(username='nieistniejacy')
        self.assertContains(resp, 'Nieprawidłowy login')
        self.assertFalse(resp.wsgi_request.user.is_authenticated)

    def test_set_password_mismatch_does_not_log_in(self):
        self._submit_username()
        resp = self.client.post('/login/', {
            'new_password': 'Supertajne123', 'new_password_confirm': 'Inne999haslo',
        }, follow=True)
        self.assertContains(resp, 'nie są identyczne')
        self.assertFalse(resp.wsgi_request.user.is_authenticated)
        self.user.refresh_from_db()
        self.assertFalse(self.user.has_usable_password())

    def test_set_password_too_weak_does_not_log_in(self):
        self._submit_username()
        resp = self.client.post('/login/', {
            'new_password': '1234', 'new_password_confirm': '1234',
        }, follow=True)
        self.assertFalse(resp.wsgi_request.user.is_authenticated)
        self.user.refresh_from_db()
        self.assertFalse(self.user.has_usable_password())

    def test_set_password_success_logs_in_and_hashes_password(self):
        self._submit_username()
        resp = self.client.post('/login/', {
            'new_password': 'Supertajne123', 'new_password_confirm': 'Supertajne123',
        }, follow=True)
        self.assertTrue(resp.wsgi_request.user.is_authenticated)
        self.assertEqual(resp.wsgi_request.user.pk, self.user.pk)
        self.user.refresh_from_db()
        self.assertTrue(self.user.has_usable_password())
        self.assertNotIn('Supertajne123', self.user.password)

    def _set_initial_password(self, password='Supertajne123'):
        self._submit_username()
        self.client.post('/login/', {'new_password': password, 'new_password_confirm': password})
        self.client.logout()
        cache.clear()

    def test_second_login_asks_for_existing_password(self):
        self._set_initial_password()
        resp = self._submit_username()
        self.assertContains(resp, 'Hasło')
        self.assertNotContains(resp, 'Nowe hasło')
        self.assertFalse(resp.wsgi_request.user.is_authenticated)

    def test_verify_correct_password_logs_in(self):
        self._set_initial_password(password='Supertajne123')
        self._submit_username()
        resp = self.client.post('/login/', {'password': 'Supertajne123'}, follow=True)
        self.assertTrue(resp.wsgi_request.user.is_authenticated)

    def test_verify_wrong_password_fails_and_locks_out_after_repeated_attempts(self):
        self._set_initial_password(password='Supertajne123')
        self._submit_username()
        for _ in range(5):
            resp = self.client.post('/login/', {'password': 'zlehaslo'}, follow=True)
        self.assertFalse(resp.wsgi_request.user.is_authenticated)
        self.assertContains(resp, 'Zbyt wiele nieudanych prób')

    def test_cancel_returns_to_username_stage(self):
        self._submit_username()
        resp = self.client.get('/login/?cancel=1', follow=True)
        self.assertContains(resp, 'Login')
        self.assertNotContains(resp, 'Nowe hasło')

    def test_admin_reset_forces_password_setup_again(self):
        self._set_initial_password()
        admin = _make_user('loginadmin', 'SD')
        admin.is_staff = True
        admin.save()
        self.client.force_login(admin)
        resp = self.client.post(f'/uzytkownicy/{self.user.pk}/reset-haslo/', follow=True)
        self.assertContains(resp, 'zresetowane')
        self.user.refresh_from_db()
        self.assertFalse(self.user.has_usable_password())

        self.client.logout()
        cache.clear()
        resp = self._submit_username()
        self.assertContains(resp, 'Nowe hasło')

    def test_non_staff_cannot_reset_password(self):
        self._set_initial_password()
        other = _make_user('loginother', 'QA')
        self.client.force_login(other)
        self.client.post(f'/uzytkownicy/{self.user.pk}/reset-haslo/')
        self.user.refresh_from_db()
        self.assertTrue(self.user.has_usable_password())


class ProductionEditLinkingTests(TestCase):
    """Powiązanie z pakowaniem jest też dostępne w formularzu edycji
    produkcji, a zapis wraca na tę samą stronę (parametr 'next')."""

    def setUp(self):
        self.sd = _make_user('sduser', 'SD')
        self.client.force_login(self.sd)
        self.sensory = FirstProduction.objects.create(
            sap_zlecenie='S1', product_name='Sensory', scope='sensory', acceptor=self.sd)
        self.packaging = FirstProduction.objects.create(
            sap_zlecenie='P1', product_name='Packaging', scope='packaging',
            fert_number='F1', recipe='R1', acceptor=self.sd)

    def test_edit_page_has_link_form_when_unlinked(self):
        resp = self.client.get(f'/{self.sensory.pk}/edytuj/')
        self.assertIsNotNone(resp.context['link_form'])
        self.assertContains(resp, 'Dodaj pakownię')

    def test_edit_page_still_has_link_form_when_already_linked(self):
        # Jedna sensoryka może mieć wiele powiązanych pakowań (patrz
        # linked_packaging_set) - formularz dodawania kolejnego zostaje
        # widoczny, nawet gdy jedno powiązanie już istnieje.
        self.packaging.linked_production = self.sensory
        self.packaging.save(update_fields=['linked_production'])
        resp = self.client.get(f'/{self.sensory.pk}/edytuj/')
        self.assertIsNotNone(resp.context['link_form'])
        self.assertContains(resp, 'Dodaj pakownię')

    def test_edit_page_has_no_link_form_for_full_scope(self):
        full = FirstProduction.objects.create(
            sap_zlecenie='F1', product_name='Full', scope='full')
        resp = self.client.get(f'/{full.pk}/edytuj/')
        self.assertIsNone(resp.context['link_form'])

    def test_link_from_edit_page_redirects_back_to_edit(self):
        edit_url = f'/{self.sensory.pk}/edytuj/'
        resp = self.client.post(f'/{self.sensory.pk}/etap2/powiaz-pakowanie/', {
            'packaging_production': self.packaging.pk,
            'next': edit_url,
        })
        self.assertRedirects(resp, edit_url)
        self.packaging.refresh_from_db()
        self.assertEqual(self.packaging.linked_production_id, self.sensory.pk)

    def test_unlink_from_edit_page_redirects_back_to_edit(self):
        self.sensory.linked_production = self.packaging
        self.sensory.save(update_fields=['linked_production'])
        self.packaging.linked_production = self.sensory
        self.packaging.save(update_fields=['linked_production'])
        edit_url = f'/{self.sensory.pk}/edytuj/'
        resp = self.client.post(f'/{self.sensory.pk}/etap2/odwiaz/', {'next': edit_url})
        self.assertRedirects(resp, edit_url)
        self.sensory.refresh_from_db()
        self.assertIsNone(self.sensory.linked_production)

    def test_unlink_without_next_falls_back_to_checklist(self):
        self.sensory.linked_production = self.packaging
        self.sensory.save(update_fields=['linked_production'])
        self.packaging.linked_production = self.sensory
        self.packaging.save(update_fields=['linked_production'])
        resp = self.client.post(f'/{self.sensory.pk}/etap2/odwiaz/')
        self.assertRedirects(resp, f'/{self.sensory.pk}/etap2/sensoryczne/')


class TeamPersonDropdownTests(TestCase):
    """Listy wyboru zespołu/akceptującego mają pokazywać czytelne Imię
    Nazwisko (nie login w formacie imie.nazwisko), a akceptującym może być
    też osoba z działu CE, nie tylko SD."""

    def setUp(self):
        self.sd = _make_user('sduser', 'SD')
        self.client.force_login(self.sd)
        self.ce = _make_user('cerson', 'CE', email='ce.person@example.com')
        self.ce.first_name, self.ce.last_name = 'Ce', 'Person'
        self.ce.save()

    def test_new_production_form_shows_full_names_not_usernames(self):
        resp = self.client.get('/nowa/')
        self.assertContains(resp, 'Sduser SD')
        self.assertNotContains(resp, '>sduser<')

    def test_acceptor_choices_include_ce_department(self):
        resp = self.client.get('/nowa/')
        self.assertContains(resp, '<option value="1">Ce Person</option>'.replace('1', str(self.ce.pk)))


class ChecklistBeforeDepartmentLockTests(TestCase):
    """Wiersze checklisty Etapu I są edytowalne tylko przez dział, który je
    nadzoruje (kolumna "Nadzór") - inne wiersze są zaszarzone/zablokowane."""

    def setUp(self):
        self.qa = _make_user('qauser', 'QA')
        self.sc = _make_user('scuser', 'SC')
        self.admin = _make_user('adminuser', 'SD')
        self.admin.is_staff = True
        self.admin.save()
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full')

    def test_qa_sees_own_row_enabled_and_other_row_disabled(self):
        self.client.force_login(self.qa)
        resp = self.client.get(f'/{self.prod.pk}/etap1/')
        self.assertFalse(resp.context['form'].fields['bom_set_status'].disabled)
        self.assertTrue(resp.context['form'].fields['order_updated_status'].disabled)

    def test_qa_cannot_write_to_other_departments_row(self):
        self.client.force_login(self.qa)
        self.client.post(f'/{self.prod.pk}/etap1/', {
            'packaging_line': '',
            'bom_set_status': 'tak',
            'order_updated_status': 'tak',
        })
        cb = self.prod.checklist_before
        self.assertEqual(cb.bom_set_status, 'tak')
        self.assertEqual(cb.order_updated_status, '')

    def test_sc_can_write_own_row_qa_cannot_overwrite_it_later(self):
        self.client.force_login(self.sc)
        self.client.post(f'/{self.prod.pk}/etap1/', {
            'packaging_line': '',
            'order_updated_status': 'tak',
        })
        self.client.logout()
        self.client.force_login(self.qa)
        self.client.post(f'/{self.prod.pk}/etap1/', {
            'packaging_line': '',
            'order_updated_status': 'nie',
            'bom_set_status': 'tak',
        })
        cb = self.prod.checklist_before
        cb.refresh_from_db()
        self.assertEqual(cb.order_updated_status, 'tak')
        self.assertEqual(cb.bom_set_status, 'tak')

    def test_staff_can_edit_every_row(self):
        self.client.force_login(self.admin)
        resp = self.client.get(f'/{self.prod.pk}/etap1/')
        self.assertFalse(resp.context['form'].fields['order_updated_status'].disabled)
        self.assertFalse(resp.context['form'].fields['bom_set_status'].disabled)


class ChecklistBeforeApproveButtonVisibilityTests(TestCase):
    """Przycisk "Zatwierdź Etap II" ma się wyświetlać jako aktywny tylko
    wtedy, gdy checklista jest w pełni wypełniona - inaczej (dla działu
    uprawnionego, ale niekompletnej checklisty) pokazuje zablokowany
    placeholder z innym komunikatem niż brak uprawnień."""

    def setUp(self):
        self.rd = _make_user('btnvisrd', 'RD')
        self.prod = FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='full')
        self.client.force_login(self.rd)

    def test_button_disabled_when_incomplete(self):
        resp = self.client.get(f'/{self.prod.pk}/etap1/')
        self.assertNotContains(resp, 'name="complete"')
        self.assertContains(resp, 'uzupełnieniu wszystkich pól')

    def test_button_active_when_complete(self):
        _create_full_checklist_before(self.prod)
        resp = self.client.get(f'/{self.prod.pk}/etap1/')
        self.assertContains(resp, 'name="complete"')


class ChecklistBeforeCompletenessAndLockTests(TestCase):
    """Zatwierdzenie Etapu II jest możliwe dopiero po wypełnieniu wszystkich
    pól Tak/Nie/Nie dotyczy (item #4), a po zatwierdzeniu checklista jest
    zablokowana do edycji (item #7)."""

    def setUp(self):
        self.admin = User.objects.create_user(username='cbadmin', password='x', is_staff=True)
        self.prod = FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='full')
        self.client.force_login(self.admin)

    def test_complete_blocked_when_fields_missing(self):
        resp = self.client.post(f'/{self.prod.pk}/etap1/', {
            'packaging_line': '', 'order_updated_status': 'tak', 'complete': '1',
        })
        self.assertRedirects(resp, f'/{self.prod.pk}/etap1/')
        self.prod.refresh_from_db()
        self.assertNotEqual(self.prod.status, 'etap1')

    def test_complete_succeeds_when_all_fields_filled(self):
        self.client.post(f'/{self.prod.pk}/etap1/', {
            'packaging_line': '', **_FULL_CHECKLIST_BEFORE_STATUS, 'complete': '1',
        })
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.status, 'etap1')
        self.assertIsNotNone(self.prod.checklist_before.completed_at)

    def test_completed_checklist_before_is_locked(self):
        self.client.post(f'/{self.prod.pk}/etap1/', {
            'packaging_line': '', **_FULL_CHECKLIST_BEFORE_STATUS, 'complete': '1',
        })
        resp = self.client.post(f'/{self.prod.pk}/etap1/', {
            'packaging_line': '', 'order_updated_status': 'nie',
        })
        self.assertRedirects(resp, f'/{self.prod.pk}/etap1/')
        self.prod.checklist_before.refresh_from_db()
        self.assertEqual(self.prod.checklist_before.order_updated_status, 'tak')

    def test_locked_checklist_before_renders_disabled_fields(self):
        self.client.post(f'/{self.prod.pk}/etap1/', {
            'packaging_line': '', **_FULL_CHECKLIST_BEFORE_STATUS, 'complete': '1',
        })
        resp = self.client.get(f'/{self.prod.pk}/etap1/')
        self.assertContains(resp, 'zablokowana')
        self.assertTrue(resp.context['form'].fields['order_updated_status'].disabled)


class PackagingApprovalOnlyPpCeDsTests(TestCase):
    """Zatwierdzenie pakowania jest dostępne WYŁĄCZNIE dla działów PP/CE/SD -
    osoba akceptująca produkcję (acceptor) z innego działu nie ma już
    wyjątku (inaczej niż sensoryka)."""

    def setUp(self):
        self.acceptor = _make_user('pkgapprovalacceptor', 'QA')
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='packaging',
            fert_number='F1', recipe='R1', acceptor=self.acceptor,
        )

    def test_acceptor_from_other_department_cannot_approve_packaging(self):
        self.client.force_login(self.acceptor)
        self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.prod.refresh_from_db()
        packaging_items = self.prod.checklist_after.packaging_items.all()
        resp = self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(packaging_items.count()),
            'packaging-INITIAL_FORMS': str(packaging_items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(packaging_items)},
            **_formset_status_fields('packaging', packaging_items),
            'complete': '1',
        })
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertNotEqual(self.prod.status, 'etap2')


class PackagingSignatureGatingTests(TestCase):
    """Przed zatwierdzeniem pakowania każda z 5 ról zespołu (SD/PP/QA/QL/CE)
    musi być jawnie rozstrzygnięta - przypisana osoba, która złożyła podpis,
    albo jawne "Nie dotyczy" - domyślny stan "---" (nierozstrzygnięty) nie
    przepuszcza zatwierdzenia (items #12-14)."""

    ROLES = ('sd', 'pp', 'qa', 'ql', 'ce')

    def setUp(self):
        self.admin = User.objects.create_user(username='pkgsiggate', password='x', is_staff=True)
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='packaging', fert_number='F1', recipe='R1')
        self.client.force_login(self.admin)
        self.people = {role: _make_user(f'pkgsig{role}', role.upper()) for role in self.ROLES}

    def _packaging_items(self):
        self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.prod.refresh_from_db()
        return self.prod.checklist_after.packaging_items.all()

    def _post(self, extra):
        items = self._packaging_items()
        return self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(items.count()),
            'packaging-INITIAL_FORMS': str(items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(items)},
            **_formset_status_fields('packaging', items),
            'complete': '1',
            **extra,
        })

    def _assigned_and_signed(self, *roles):
        extra = {}
        for role in roles:
            extra[f'person_{role}'] = str(self.people[role].pk)
            extra[f'sig_{role}'] = 'data:image/png;base64,abc'
        return extra

    def _na(self, *roles):
        return {f'person_{role}': 'na' for role in roles}

    def test_blocks_when_one_role_left_undecided(self):
        # QA pozostaje "---" (nierozstrzygnięte) - blokuje zatwierdzenie,
        # mimo że reszta jest rozstrzygnięta.
        extra = {
            **self._assigned_and_signed('sd', 'pp', 'ce'),
            **self._na('ql'),
        }
        resp = self._post(extra)
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertNotEqual(self.prod.status, 'etap2')
        self.assertIsNone(self.prod.checklist_after.completed_at)

    def test_blocks_when_assigned_person_has_not_signed(self):
        extra = {
            'person_sd': str(self.people['sd'].pk), 'sig_sd': 'data:image/png;base64,abc',
            'person_pp': str(self.people['pp'].pk),  # brak sig_pp
            **self._na('qa', 'ql', 'ce'),
        }
        resp = self._post(extra)
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertNotEqual(self.prod.status, 'etap2')

    def test_all_explicit_na_allows_complete(self):
        resp = self._post(self._na(*self.ROLES))
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.status, 'etap2')
        self.assertIsNotNone(self.prod.checklist_after.completed_at)
        for role in self.ROLES:
            self.assertTrue(getattr(self.prod, f'pkg_na_{role}'))
            self.assertIsNone(getattr(self.prod, f'person_{role}'))

    def test_mix_of_assigned_signed_and_na_allows_complete(self):
        extra = {
            **self._assigned_and_signed('sd', 'pp', 'qa', 'ql'),
            **self._na('ce'),
        }
        resp = self._post(extra)
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.status, 'etap2')

    def test_assigning_person_after_na_clears_na_flag(self):
        # Zapis roboczy (bez "complete") z SD jako "nie dotyczy".
        items = self._packaging_items()
        self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(items.count()),
            'packaging-INITIAL_FORMS': str(items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(items)},
            **self._na(*self.ROLES),
            'save': '1',
        })
        self.prod.refresh_from_db()
        self.assertTrue(self.prod.pkg_na_sd)
        # Kolejny zapis roboczy z nowo przypisaną osobą dla SD - jawne "nie
        # dotyczy" powinno ustąpić realnemu przypisaniu.
        self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(items.count()),
            'packaging-INITIAL_FORMS': str(items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(items)},
            'person_sd': str(self.people['sd'].pk),
            **self._na('pp', 'qa', 'ql', 'ce'),
            'save': '1',
        })
        self.prod.refresh_from_db()
        self.assertFalse(self.prod.pkg_na_sd)
        self.assertEqual(self.prod.person_sd_id, self.people['sd'].pk)

    def test_undecided_role_shown_as_dash_in_status_list(self):
        resp = self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.assertContains(resp, 'QL –')
        self.assertContains(resp, '---')

    def test_na_role_shown_in_status_list(self):
        self._post(self._na(*self.ROLES))
        resp = self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.assertContains(resp, 'Nie dotyczy')


class PackagingChecklistCompletenessAndLockTests(TestCase):
    """Zatwierdzenie pakowania wymaga wypełnienia statusu każdej pozycji
    (item #4) i blokuje dalszą edycję po zatwierdzeniu (item #7)."""

    def setUp(self):
        self.admin = User.objects.create_user(username='pkgadmin', password='x', is_staff=True)
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='packaging', fert_number='F1', recipe='R1')
        self.client.force_login(self.admin)
        self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.prod.refresh_from_db()

    def test_complete_blocked_when_statuses_missing(self):
        packaging_items = self.prod.checklist_after.packaging_items.all()
        resp = self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(packaging_items.count()),
            'packaging-INITIAL_FORMS': str(packaging_items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(packaging_items)},
            'complete': '1',
        })
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertIsNone(self.prod.checklist_after.completed_at)

    def test_completed_packaging_is_locked(self):
        packaging_items = self.prod.checklist_after.packaging_items.all()
        _mark_packaging_na(self.prod)
        self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(packaging_items.count()),
            'packaging-INITIAL_FORMS': str(packaging_items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(packaging_items)},
            **_formset_status_fields('packaging', packaging_items),
            **_PACKAGING_ALL_NA,
            'complete': '1',
        })
        resp = self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.assertContains(resp, 'zablokowana')
        resp = self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(packaging_items.count()),
            'packaging-INITIAL_FORMS': str(packaging_items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(packaging_items)},
        })
        self.assertRedirects(resp, f'/{self.prod.pk}/etap2/pakowanie/')


class ChecklistPageAccessGateTests(TestCase):
    """Checklisty produkcyjne (sensoryka/pakowanie) są dostępne tylko dla
    działów należących do odpowiedniego zespołu (item #3)."""

    def setUp(self):
        self.outsider = _make_user('gateoutsider', 'IT')
        self.prod = FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='full')

    def test_outsider_cannot_view_sensory_checklist(self):
        self.client.force_login(self.outsider)
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.assertRedirects(resp, f'/{self.prod.pk}/')

    def test_outsider_cannot_view_packaging_checklist(self):
        self.client.force_login(self.outsider)
        resp = self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.assertRedirects(resp, f'/{self.prod.pk}/')

    def test_sd_can_view_both_checklists(self):
        sd = _make_user('gatesd', 'SD')
        self.client.force_login(sd)
        self.assertEqual(self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/').status_code, 200)
        self.assertEqual(self.client.get(f'/{self.prod.pk}/etap2/pakowanie/').status_code, 200)


class ItDepartmentTests(TestCase):
    """Dział "IT" istnieje tylko do oznaczenia konta w panelu użytkowników -
    nie ma być widoczny w checklistach ani listach wyboru zespołu/
    akceptującego produkcji."""

    def setUp(self):
        self.admin = _make_user('adminuser', 'SD')
        self.admin.is_staff = True
        self.admin.save()
        self.client.force_login(self.admin)

    def test_it_selectable_when_creating_user(self):
        resp = self.client.get('/uzytkownicy/nowy/')
        self.assertContains(resp, '<option value="IT">IT</option>')

    def test_it_user_can_be_created_and_edited(self):
        resp = self.client.post('/uzytkownicy/nowy/', {
            'full_name': 'It Person', 'email': 'it.person@example.com',
            'department': 'IT', 'chip_number': '55555',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        user = User.objects.get(email='it.person@example.com')
        self.assertEqual(user.profile.department, 'IT')

        resp = self.client.post(f'/uzytkownicy/{user.pk}/edytuj/', {
            'full_name': 'It Person', 'email': 'it.person@example.com', 'department': 'IT',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)

    def test_it_department_not_in_production_team_or_acceptor_choices(self):
        resp = self.client.get('/nowa/')
        self.assertNotContains(resp, '<option value="IT">IT</option>')

    def test_it_user_sees_all_checklist_before_rows_disabled(self):
        it_user = _make_user('ituser', 'IT')
        self.client.force_login(it_user)
        prod = FirstProduction.objects.create(sap_zlecenie='9', product_name='Y', scope='full')
        resp = self.client.get(f'/{prod.pk}/etap1/')
        self.assertTrue(resp.context['form'].fields['order_updated_status'].disabled)
        self.assertTrue(resp.context['form'].fields['bom_set_status'].disabled)


class ProductionFieldDeptLockTests(TestCase):
    """"Szczegółowe informacje" (poza zakresem produkcji i komentarzem) i
    "Numery" są edytowalne tylko przez dział nadzorujący (SD, wyjątek: zakres
    produkcji - SC; komentarz - każdy; Numery - RD)."""

    def setUp(self):
        self.rd = _make_user('rduser', 'RD')
        self.sd = _make_user('sduser', 'SD')
        self.sc = _make_user('scuser', 'SC')
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full',
            zmiany='stare', rd_number='R1', recipe='old-recipe')

    def test_rd_can_change_scope_and_numery_but_not_other_szczegolowe_fields(self):
        # Zakres produkcji (scope) jest edytowalny przez R&D i SC (patrz
        # PRODUCTION_FIELD_DEPT_LOCKS) - inaczej niż reszta "Szczegółowych
        # informacji" (zmiany itp.), zablokowana dla RD.
        self.client.force_login(self.rd)
        resp = self.client.post(f'/{self.prod.pk}/edytuj/', {
            'sap_zlecenie': '1', 'sap_material': '', 'product_name': 'X', 'scope': 'sensory',
            'zmiany': 'nowe', 'rd_number': 'R2', 'recipe': 'new-recipe',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.scope, 'sensory')    # scope - R&D (i SC) może
        self.assertEqual(self.prod.zmiany, 'stare')     # SD pole - bez zmian
        self.assertEqual(self.prod.rd_number, 'R2')      # Numery - RD może
        self.assertEqual(self.prod.recipe, 'new-recipe')

    def test_sc_can_change_scope_but_not_other_szczegolowe_fields(self):
        self.client.force_login(self.sc)
        resp = self.client.post(f'/{self.prod.pk}/edytuj/', {
            'sap_zlecenie': '1', 'sap_material': '', 'product_name': 'X', 'scope': 'sensory',
            'zmiany': 'nowe',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.scope, 'sensory')
        self.assertEqual(self.prod.zmiany, 'stare')

    def test_sd_can_change_szczegolowe_informacje_but_not_numery(self):
        self.client.force_login(self.sd)
        resp = self.client.post(f'/{self.prod.pk}/edytuj/', {
            'sap_zlecenie': '1', 'sap_material': '', 'product_name': 'X', 'scope': 'full',
            'zmiany': 'nowe', 'rd_number': 'R3',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.zmiany, 'nowe')
        self.assertEqual(self.prod.rd_number, 'R1')

    def test_komentarz_editable_by_everyone(self):
        self.client.force_login(self.rd)
        resp = self.client.post(f'/{self.prod.pk}/edytuj/', {
            'sap_zlecenie': '1', 'sap_material': '', 'product_name': 'X', 'scope': 'full',
            'komentarz': 'uwaga od RD',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.komentarz, 'uwaga od RD')

    def test_admin_bypasses_all_locks(self):
        self.rd.is_staff = True
        self.rd.save()
        self.client.force_login(self.rd)
        resp = self.client.post(f'/{self.prod.pk}/edytuj/', {
            'sap_zlecenie': '1', 'sap_material': '', 'product_name': 'X', 'scope': 'sensory',
            'zmiany': 'nowe przez admina',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.scope, 'sensory')
        self.assertEqual(self.prod.zmiany, 'nowe przez admina')

    def test_new_production_can_still_be_created_by_non_sd_department(self):
        # scope wymaga wartości (brak blank=True) - disabled=True nie może
        # blokować tworzenia nowej produkcji nawet przez dział bez dostępu
        # do tego pola (spada na domyślną wartość modelu). Tylko R&D i SC
        # mają dostęp do scope - używamy więc SD, który go nie ma.
        self.client.force_login(self.sd)
        resp = self.client.post('/nowa/', {
            'sap_zlecenie': '2', 'sap_material': '', 'product_name': 'Nowa', 'scope': 'sensory',
            'zmiany': '1 zmiana',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        self.assertEqual(FirstProduction.objects.get(sap_zlecenie='2').scope, 'full')


class ProductionReminderTests(TestCase):
    """Przypomnienie 24h przed zaplanowaną produkcją, do całej puli mailowej +
    zespołu danej produkcji, niezależne od przypomnienia w dniu produkcji."""

    def setUp(self):
        from django.utils import timezone
        self.sd = _make_user('sduser', 'SD')
        self.tomorrow = timezone.localdate() + timezone.timedelta(days=1)
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full',
            data_produkcji=self.tomorrow, person_sd=self.sd)

    def test_sends_24h_reminder_for_production_tomorrow(self):
        from .views import _send_24h_before_production_reminders
        _send_24h_before_production_reminders()
        self.prod.refresh_from_db()
        self.assertIsNotNone(self.prod.reminder_24h_sent_at)
        reminder_mail = next(m for m in mail.outbox if 'Za 24h produkcja' in m.subject)
        self.assertIn(self.sd.email, reminder_mail.to)

    def test_does_not_resend_same_day(self):
        from .views import _send_24h_before_production_reminders
        _send_24h_before_production_reminders()
        mail.outbox.clear()
        _send_24h_before_production_reminders()
        self.assertEqual(len(mail.outbox), 0)

    def test_does_not_fire_for_production_not_tomorrow(self):
        from django.utils import timezone
        from .views import _send_24h_before_production_reminders
        self.prod.data_produkcji = timezone.localdate()
        self.prod.save(update_fields=['data_produkcji'])
        _send_24h_before_production_reminders()
        self.assertEqual(len(mail.outbox), 0)

    def test_does_not_fire_for_released_production(self):
        from .views import _send_24h_before_production_reminders
        self.prod.status = 'zwolniona'
        self.prod.save(update_fields=['status'])
        _send_24h_before_production_reminders()
        self.assertEqual(len(mail.outbox), 0)


class ChecklistBeforeConfirmationStampTests(TestCase):
    """Zapisanie checklisty Etapu I przez osobę z działu nadzorującego ma
    automatycznie zaciągnąć jej imię i nazwisko do pola potwierdzenia tego
    działu (nie ręczne wpisywanie) - widoczne potem w PDF Etapu I."""

    def setUp(self):
        self.rd = _make_user('rduser', 'RD')
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full')

    def test_saving_stamps_full_name_for_own_department(self):
        self.client.force_login(self.rd)
        resp = self.client.post(f'/{self.prod.pk}/etap1/', {'save': '1'})
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        cb = self.prod.checklist_before
        self.assertEqual(cb.confirm_rd, self.rd.get_full_name())

    def test_confirm_field_is_not_directly_submittable(self):
        # Nikt nie może wpisać cudzego potwierdzenia ręcznie przez POST -
        # confirm_* jest wyłączone z formularza.
        self.client.force_login(self.rd)
        self.client.post(f'/{self.prod.pk}/etap1/', {
            'save': '1', 'confirm_sd': 'Podszywacz', 'confirm_ce': 'Podszywacz',
        })
        cb = self.prod.checklist_before
        self.assertEqual(cb.confirm_sd, '')
        self.assertEqual(cb.confirm_ce, '')

    def test_department_without_confirm_mapping_does_not_stamp_anything(self):
        it_user = _make_user('ituser', 'IT')
        self.client.force_login(it_user)
        self.client.post(f'/{self.prod.pk}/etap1/', {'save': '1'})
        cb = self.prod.checklist_before
        for field in ('confirm_rd', 'confirm_sd', 'confirm_sc', 'confirm_qa', 'confirm_ql', 'confirm_te', 'confirm_pp', 'confirm_ce'):
            self.assertEqual(getattr(cb, field), '')


class StageRelabelTests(TestCase):
    """Etapy przesunięte o jeden w górę po dodaniu "Etap I - Dane SAP" jako
    pierwszego etapu (dawny Etap I to teraz Etap II, itd)."""

    def setUp(self):
        self.sd = _make_user('sduser', 'SD')
        self.client.force_login(self.sd)
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full')

    def test_production_detail_step_indicator_has_new_labels(self):
        resp = self.client.get(f'/{self.prod.pk}/')
        self.assertContains(resp, 'Etap I - Dane SAP')
        self.assertContains(resp, 'Etap II – Checklista przed produkcją')
        self.assertContains(resp, 'Etap III – Checklista po produkcji')
        self.assertContains(resp, 'Etap IV – Zwolnienie do produkcji')

    def test_checklist_before_is_now_etap_ii(self):
        resp = self.client.get(f'/{self.prod.pk}/etap1/')
        self.assertContains(resp, 'Etap II – Checklista przed produkcją')

    def test_checklist_after_sensory_is_now_etap_iii(self):
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.assertContains(resp, 'Etap III – Parametry sensoryczne')


class TeamSelectionMovedToChecklistTests(TestCase):
    """Zespół nie jest już wybierany przy edycji produkcji - jest wybierany
    bezpośrednio na checkliście sensoryki (SD, QA, R&D, PT, CE, Sprzedaż
    Lubeck) i pakowania (SD, PP, QA, QL, CE, Sprzedaż Lubeck). "Jeden tablet" -
    bez blokady działowej każdy zalogowany użytkownik może uzupełnić dowolną
    rolę (patrz RDFullTeamAccessTests)."""

    def setUp(self):
        self.sd = _make_user('sduser', 'SD')
        self.qa = _make_user('qauser', 'QA')
        self.rd = _make_user('rduser', 'RD')
        self.pt = _make_user('ptuser', 'TE')
        self.ce = _make_user('ceuser', 'CE')
        self.sl = _make_user('sluser', 'SL')
        self.pp = _make_user('ppuser', 'PP')
        self.ql = _make_user('qluser', 'QL')
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full')

    def test_production_edit_form_has_no_team_section(self):
        self.client.force_login(self.sd)
        resp = self.client.get(f'/{self.prod.pk}/edytuj/')
        self.assertNotContains(resp, 'name="person_rd"')
        self.assertNotContains(resp, 'name="person_sl"')

    def test_sensory_checklist_shows_team_picker_with_correct_roles(self):
        self.client.force_login(self.sd)
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        for field in ('person_sd', 'person_qa', 'person_rd', 'person_te', 'person_ce', 'person_sl'):
            self.assertContains(resp, f'name="{field}"')
        self.assertNotContains(resp, 'name="person_pp"')
        self.assertNotContains(resp, 'name="person_ql"')

    def test_packaging_checklist_shows_team_picker_with_correct_roles(self):
        self.client.force_login(self.sd)
        resp = self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        for field in ('person_sd', 'person_pp', 'person_qa', 'person_ql', 'person_ce'):
            self.assertContains(resp, f'name="{field}"')
        self.assertNotContains(resp, 'name="person_rd"')
        self.assertNotContains(resp, 'name="person_te"')
        # Sprzedaż Lubeck (zdjęcie zamiast podpisu) bierze udział tylko w
        # sensoryce - nie jest już częścią zespołu pakowania.
        self.assertNotContains(resp, 'name="person_sl"')
        self.assertNotContains(resp, 'name="photo_sl"')

    def _sensory_post(self, extra):
        self.prod.refresh_from_db()
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.prod.refresh_from_db()
        sensory_params = self.prod.checklist_after.sensory_params.all()
        data = {
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            'save': '1',
        }
        data.update(extra)
        return self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', data)

    def test_rd_user_can_pick_any_role(self):
        self.client.force_login(self.rd)
        self._sensory_post({'person_rd': str(self.rd.pk), 'person_sd': str(self.sd.pk)})
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.person_rd_id, self.rd.pk)
        self.assertEqual(self.prod.person_sd_id, self.sd.pk)

    def test_sd_user_can_pick_sl_role(self):
        self.client.force_login(self.sd)
        self._sensory_post({'person_sl': str(self.sl.pk)})
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.person_sl_id, self.sl.pk)

    def test_qa_user_can_pick_sl_role(self):
        # "Jeden tablet" - bez blokady działowej każdy może wybrać dowolną rolę.
        self.client.force_login(self.qa)
        self._sensory_post({'person_sl': str(self.sl.pk), 'person_qa': str(self.qa.pk)})
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.person_sl_id, self.sl.pk)
        self.assertEqual(self.prod.person_qa_id, self.qa.pk)

    def test_packaging_prefills_sd_qa_ce_from_sensory(self):
        # "Jeden tablet" - jedna osoba uzupełnia od razu całą listę w jednym
        # zapisie checklisty sensorycznej, zamiast każda rola osobno.
        self.client.force_login(self.sd)
        self._sensory_post({
            'person_sd': str(self.sd.pk),
            'person_qa': str(self.qa.pk),
            'person_ce': str(self.ce.pk),
        })

        resp = self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.assertContains(resp, f'<option value="{self.sd.pk}" selected>')
        self.assertContains(resp, f'<option value="{self.qa.pk}" selected>')
        self.assertContains(resp, f'<option value="{self.ce.pk}" selected>')

    def test_acceptor_field_locked_to_sd_and_ce(self):
        rd_user = self.rd
        self.client.force_login(rd_user)
        resp = self.client.get(f'/{self.prod.pk}/edytuj/')
        self.assertTrue(resp.context['form'].fields['acceptor'].disabled)

        self.client.force_login(self.sd)
        resp = self.client.get(f'/{self.prod.pk}/edytuj/')
        self.assertFalse(resp.context['form'].fields['acceptor'].disabled)

        self.client.force_login(self.ce)
        resp = self.client.get(f'/{self.prod.pk}/edytuj/')
        self.assertFalse(resp.context['form'].fields['acceptor'].disabled)


class SensoryLockAfterFirstCompletionTests(TestCase):
    """Sensoryka ma być uzupełniana raz i tylko raz ma być wysyłany mail -
    po zatwierdzeniu ("next") checklista jest zablokowana, chyba że korekta
    z Etapu IV wraca do etapu sensorycznego (odblokowuje dokładnie raz)."""

    def setUp(self):
        self.sd = _make_user('sduser', 'SD')
        self.client.force_login(self.sd)
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full', person_sd=self.sd, acceptor=self.sd)
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')

    def _sensory_params(self):
        self.prod.refresh_from_db()
        return self.prod.checklist_after.sensory_params.all()

    def _submit_next(self):
        sensory_params = self._sensory_params()
        return self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            **_formset_status_fields('sensory', sensory_params),
            'person_sd': str(self.sd.pk),
            'next': '1',
        })

    def test_first_submission_sets_lock_and_sends_one_email(self):
        self._submit_next()
        ca = self.prod.checklist_after
        ca.refresh_from_db()
        self.assertIsNotNone(ca.sensory_completed_at)
        sent = [m for m in mail.outbox if 'Sensoryka zaakceptowana' in m.subject]
        self.assertEqual(len(sent), 1)

    def test_second_submission_is_blocked_and_no_extra_email(self):
        self._submit_next()
        mail.outbox.clear()
        resp = self._submit_next()
        self.assertRedirects(resp, f'/{self.prod.pk}/etap2/sensoryczne/')
        sent = [m for m in mail.outbox if 'Sensoryka zaakceptowana' in m.subject]
        self.assertEqual(len(sent), 0)

    def test_locked_page_renders_disabled_fields(self):
        self._submit_next()
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.assertContains(resp, 'zablokowana')
        self.assertTrue(resp.context['form'].fields['uwagi'].disabled)
        self.assertTrue(resp.context['sensory_fs'].forms[0].fields['status'].disabled)
        self.assertNotContains(resp, 'Zatwierdź sensorykę')

    def test_correction_to_sensory_unlocks_exactly_once(self):
        self._submit_next()
        # przejdź przez pakowanie do etapu IV
        self.prod.refresh_from_db()
        packaging_items = self.prod.checklist_after.packaging_items.all()
        _mark_packaging_na(self.prod)
        self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(packaging_items.count()),
            'packaging-INITIAL_FORMS': str(packaging_items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(packaging_items)},
            **_formset_status_fields('packaging', packaging_items),
            **_PACKAGING_ALL_NA,
            'complete': '1',
        })
        self.client.post(f'/{self.prod.pk}/etap3/', {
            'decision': 'correction',
            'correction_comment': 'Popraw sensorykę',
            'correction_return_stage': 'sensory',
            'acceptance_signature': '',
        })
        ca = self.prod.checklist_after
        ca.refresh_from_db()
        self.assertIsNone(ca.sensory_completed_at)

        # odblokowane raz - da się uzupełnić i zatwierdzić ponownie
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.assertNotContains(resp, 'zablokowana')
        self._submit_next()
        ca.refresh_from_db()
        self.assertIsNotNone(ca.sensory_completed_at)

        # a teraz zablokowane znowu
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.assertContains(resp, 'zablokowana')


class BulkEmailToggleTests(TestCase):
    """Globalny przełącznik (Zarządzanie → Adresy email) wyłącza wysyłkę
    maili do grupy mailowej/zespołu - do bezpiecznego testowania aplikacji
    bez zalewania prawdziwych adresów. Nie dotyczy testowego maila."""

    def setUp(self):
        self.sd = _make_user('sduser', 'SD')
        self.sd.is_staff = True
        self.sd.save()
        self.client.force_login(self.sd)
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full', person_sd=self.sd)

    def test_enabled_by_default(self):
        self.assertTrue(EmailSettings.get_solo().bulk_emails_enabled)

    def test_toggle_view_flips_setting(self):
        resp = self.client.post('/ustawienia/maile/przelacz/')
        self.assertRedirects(resp, '/ustawienia/maile/')
        self.assertFalse(EmailSettings.get_solo().bulk_emails_enabled)
        self.client.post('/ustawienia/maile/przelacz/')
        self.assertTrue(EmailSettings.get_solo().bulk_emails_enabled)

    def test_disabled_blocks_actual_send_but_logs_as_skipped(self):
        from .views import _send_and_log
        settings_row = EmailSettings.get_solo()
        settings_row.bulk_emails_enabled = False
        settings_row.save()

        result = _send_and_log(self.prod, 'Temat', 'Treść', ['a@example.com'])
        self.assertTrue(result)
        self.assertEqual(len(mail.outbox), 0)
        log = EmailLog.objects.filter(production=self.prod).last()
        self.assertTrue(log.skipped)
        self.assertTrue(log.success)

    def test_enabled_sends_normally(self):
        from .views import _send_and_log
        result = _send_and_log(self.prod, 'Temat', 'Treść', ['a@example.com'])
        self.assertTrue(result)
        self.assertEqual(len(mail.outbox), 1)
        log = EmailLog.objects.filter(production=self.prod).last()
        self.assertFalse(log.skipped)

    def test_disabled_blocks_sensory_accepted_email(self):
        settings_row = EmailSettings.get_solo()
        settings_row.bulk_emails_enabled = False
        settings_row.save()
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.prod.refresh_from_db()
        sensory_params = self.prod.checklist_after.sensory_params.all()
        self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            **_formset_status_fields('sensory', sensory_params),
            'person_sd': str(self.sd.pk),
            'next': '1',
        })
        self.assertEqual(len(mail.outbox), 0)
        log = EmailLog.objects.filter(subject__icontains='Sensoryka zaakceptowana').last()
        self.assertIsNotNone(log)
        self.assertTrue(log.skipped)

    def test_disabled_does_not_block_test_email_button(self):
        settings_row = EmailSettings.get_solo()
        settings_row.bulk_emails_enabled = False
        settings_row.save()
        resp = self.client.post('/ustawienia/maile/test/', {'test_email': 'ktos@example.com'})
        self.assertRedirects(resp, '/ustawienia/maile/')
        self.assertEqual(len(mail.outbox), 1)


class LabSamplesDeliveredDefaultTests(TestCase):
    """Pole "Czy dostarczono próbki do laboratorium?" nie ma pokazywać pustej
    opcji ("- Select an option -") - tylko Tak/Nie, domyślnie zaznaczone Nie."""

    def setUp(self):
        self.sd = _make_user('sduser', 'SD')
        self.client.force_login(self.sd)
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full', person_sd=self.sd)

    def test_new_checklist_defaults_to_nie(self):
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.checklist_after.lab_samples_delivered, 'nie')

    def test_radio_has_no_blank_option(self):
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.assertNotContains(resp, 'Select an option')
        self.assertContains(resp, 'value="tak"')
        self.assertContains(resp, 'value="nie"')

    def test_nie_is_preselected_by_default(self):
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        form = resp.context['form']
        self.assertEqual(form.initial.get('lab_samples_delivered') or form['lab_samples_delivered'].value(), 'nie')


class ZarzadzanieAdminOnlyTests(TestCase):
    """Cała sekcja "Zarządzanie" (Użytkownicy, Adresy email) jest dostępna
    tylko dla roli Admin (is_staff)."""

    def setUp(self):
        self.admin = _make_user('adminuser', 'SD')
        self.admin.is_staff = True
        self.admin.save()
        self.other = _make_user('other', 'QA')

    def test_non_admin_cannot_reach_notification_email_views(self):
        self.client.force_login(self.other)
        for path in ('/ustawienia/maile/', '/ustawienia/maile/przelacz/', '/ustawienia/maile/test/'):
            resp = self.client.post(path) if path != '/ustawienia/maile/' else self.client.get(path)
            self.assertEqual(resp.status_code, 302, f'{path} should redirect for non-admin')

    def test_non_admin_does_not_see_zarzadzanie_nav(self):
        self.client.force_login(self.other)
        resp = self.client.get('/')
        self.assertNotContains(resp, 'Adresy email')
        self.assertNotContains(resp, 'Admin panel')

    def test_admin_sees_zarzadzanie_nav(self):
        self.client.force_login(self.admin)
        resp = self.client.get('/')
        self.assertContains(resp, 'Adresy email')
        self.assertContains(resp, 'Admin panel')

    def test_admin_can_reach_notification_email_list(self):
        self.client.force_login(self.admin)
        resp = self.client.get('/ustawienia/maile/')
        self.assertEqual(resp.status_code, 200)


class ReleaseProductionRestrictedToSdCeTests(TestCase):
    """Etap IV (Akceptacja SD i zwolnienie do sprzedaży) - tylko dla działu
    SD, żeby nikt poza grupą zwalniającą nie mógł tam wejść/zatwierdzić."""

    def setUp(self):
        self.sd = _make_user('sduser', 'SD')
        self.ce = _make_user('ceuser', 'CE')
        self.rd = _make_user('rduser', 'RD')
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full', person_sd=self.sd, acceptor=self.sd)
        _create_full_checklist_before(self.prod)
        self.client.force_login(self.rd)
        self.client.post(f'/{self.prod.pk}/etap1/', {'complete': '1', **_FULL_CHECKLIST_BEFORE_STATUS})
        self.client.force_login(self.sd)
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.prod.refresh_from_db()
        sensory_params = self.prod.checklist_after.sensory_params.all()
        self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            **_formset_status_fields('sensory', sensory_params),
            'person_sd': str(self.sd.pk),
            'next': '1',
        })
        packaging_items = self.prod.checklist_after.packaging_items.all()
        _mark_packaging_na(self.prod)
        self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(packaging_items.count()),
            'packaging-INITIAL_FORMS': str(packaging_items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(packaging_items)},
            **_formset_status_fields('packaging', packaging_items),
            **_PACKAGING_ALL_NA,
            'complete': '1',
        })

    def test_rd_cannot_reach_release_view(self):
        self.client.force_login(self.rd)
        resp = self.client.get(f'/{self.prod.pk}/etap3/')
        self.assertRedirects(resp, f'/{self.prod.pk}/')

        resp = self.client.post(f'/{self.prod.pk}/etap3/', {
            'decision': 'accept', 'acceptance_signature': '',
        })
        self.assertRedirects(resp, f'/{self.prod.pk}/')
        self.prod.refresh_from_db()
        self.assertNotEqual(self.prod.status, 'zwolniona')

    def test_sd_can_reach_release_view(self):
        self.client.force_login(self.sd)
        resp = self.client.get(f'/{self.prod.pk}/etap3/')
        self.assertEqual(resp.status_code, 200)

    def test_ce_cannot_reach_release_view(self):
        self.client.force_login(self.ce)
        resp = self.client.get(f'/{self.prod.pk}/etap3/')
        self.assertRedirects(resp, f'/{self.prod.pk}/')

    def test_release_button_hidden_from_rd_on_production_detail(self):
        self.client.force_login(self.rd)
        resp = self.client.get(f'/{self.prod.pk}/')
        self.assertNotContains(resp, f'href="/{self.prod.pk}/etap3/"')

    def test_release_button_shown_to_sd_on_production_detail(self):
        self.client.force_login(self.sd)
        resp = self.client.get(f'/{self.prod.pk}/')
        self.assertContains(resp, f'href="/{self.prod.pk}/etap3/"')


class MachineSuitableNadzorLabelTests(TestCase):
    """Pytanie o przystosowanie maszyny jest rozbite na dwa osobne wiersze wg
    nadzoru - produkcyjna (PT / R&D) i pakująca (CE / PP) - zarówno w
    checkliście jak i w wygenerowanym PDF-ie Etapu I i Etapu III."""

    def setUp(self):
        self.sd = _make_user('sduser', 'SD')
        self.client.force_login(self.sd)
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full')

    def test_checklist_before_shows_split_nadzor(self):
        # Literał przekazany przez {% include ... with nadzor="..." %} jest
        # traktowany jako bezpieczny przez silnik szablonów - renderuje się
        # bez escapowania "&" (inaczej niż w PDF, gdzie "&amp;" jest wpisane
        # wprost w HTML szablonu).
        resp = self.client.get(f'/{self.prod.pk}/etap1/')
        self.assertContains(resp, 'PT / R&D')
        self.assertContains(resp, 'CE / PP')

    def test_pdf_etap1_shows_split_nadzor(self):
        # Ostateczna odpowiedź to binarny, skompresowany PDF (WeasyPrint) -
        # zwykły tekst nie występuje w bajtach strumienia. Renderujemy więc
        # bezpośrednio szablon (ten sam, którego używa widok pdf_etap1) i
        # sprawdzamy wygenerowany HTML przed konwersją do PDF.
        from django.template.loader import render_to_string
        cb = getattr(self.prod, 'checklist_before', None)
        html = render_to_string('productions/pdf/etap1.html', {'production': self.prod, 'cb': cb})
        self.assertIn('PT / R&amp;D', html)
        self.assertIn('CE / PP', html)

    def test_pdf_etap3_shows_split_nadzor(self):
        from django.template.loader import render_to_string
        cb = getattr(self.prod, 'checklist_before', None)
        html = render_to_string('productions/pdf/etap3.html', {
            'production': self.prod, 'cb': cb, 'ca': None,
            'sensory': [], 'packaging': [], 'team_signatures': [], 'sl_photo': None, 'photo_uris': [],
        })
        self.assertIn('PT / R&amp;D', html)
        self.assertIn('CE / PP', html)

    def test_pdf_etap1_nadzor_labels_have_no_explanatory_text(self):
        # Kolumna Nadzór ma pokazywać tylko skróty działów ("R&D / QL",
        # "R&D / QA"), bez dopisków tłumaczących kiedy dany dział nadzoruje.
        resp = self.client.get(f'/{self.prod.pk}/pdf/etap1/')
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn('w przypadku przenoszenia między zakładami'.encode(), resp.content)
        self.assertNotIn('w przypadku mieszanek'.encode(), resp.content)


class MachineSuitableRowMultiDeptEditTests(TestCase):
    """Wiersz maszyny produkcyjnej jest nadzorowany przez PT i R&D, wiersz
    maszyny pakującej przez CE i PP - każdy z tych działów może edytować
    tylko swój wiersz."""

    def setUp(self):
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full')

    def _disabled(self, dept, field):
        import uuid
        user = _make_user(f'{dept.lower()}user{uuid.uuid4().hex[:6]}', dept)
        self.client.force_login(user)
        resp = self.client.get(f'/{self.prod.pk}/etap1/')
        return resp.context['form'].fields[field].disabled

    def test_pt_rd_can_edit_production_row(self):
        self.assertFalse(self._disabled('TE', 'machine_suitable_production_status'))
        self.assertFalse(self._disabled('RD', 'machine_suitable_production_status'))

    def test_ce_pp_can_edit_packaging_row(self):
        self.assertFalse(self._disabled('CE', 'machine_suitable_packaging_status'))
        self.assertFalse(self._disabled('PP', 'machine_suitable_packaging_status'))

    def test_ce_cannot_edit_production_row(self):
        self.assertTrue(self._disabled('CE', 'machine_suitable_production_status'))

    def test_pt_cannot_edit_packaging_row(self):
        self.assertTrue(self._disabled('TE', 'machine_suitable_packaging_status'))

    def test_unrelated_department_cannot_edit_either_row(self):
        self.assertTrue(self._disabled('SD', 'machine_suitable_production_status'))
        self.assertTrue(self._disabled('SD', 'machine_suitable_packaging_status'))

    def test_ce_user_saving_stamps_confirm_ce(self):
        ce = _make_user('ceuser', 'CE')
        self.client.force_login(ce)
        resp = self.client.post(f'/{self.prod.pk}/etap1/', {
            'save': '1', 'machine_suitable_packaging_status': 'tak',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        cb = self.prod.checklist_before
        self.assertEqual(cb.confirm_ce, ce.get_full_name())
        self.assertEqual(cb.machine_suitable_packaging_status, 'tak')


class MachineSuitableRowLockDeptCodeTests(TestCase):
    """Dział nadzorujący wiersz maszyny produkcyjnej to PT, którego wewnętrzny
    kod w DEPT_CHOICES to 'TE' (nie 'PT') - blokada edycji wiersza musi
    porównywać się do właściwego kodu, inaczej prawdziwy użytkownik działu
    PT nigdy nie mógłby edytować własnego wiersza."""

    def setUp(self):
        self.pt = _make_user('ptuser', 'TE')
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full')

    def test_pt_department_user_can_edit_machine_suitable_row(self):
        self.client.force_login(self.pt)
        resp = self.client.get(f'/{self.prod.pk}/etap1/')
        self.assertFalse(resp.context['form'].fields['machine_suitable_production_status'].disabled)

    def test_pt_department_user_edit_is_saved(self):
        self.client.force_login(self.pt)
        resp = self.client.post(f'/{self.prod.pk}/etap1/', {
            'save': '1', 'machine_suitable_production_status': 'tak',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        cb = self.prod.checklist_before
        self.assertEqual(cb.machine_suitable_production_status, 'tak')


class ChecklistBeforeStaffMultiDeptConfirmationTests(TestCase):
    """Administrator (is_staff) nie ma własnego działu nadzorującego, ale
    dzięki obejściu blokady wierszy może w jednym zapisie wypełnić wiersze
    kilku działów - potwierdzenia mają być zaciągnięte dla każdego z nich
    (nie pozostawać puste, bo admin sam nie należy do żadnego działu)."""

    def setUp(self):
        self.admin = User.objects.create_user(
            username='admin', password='x', first_name='Ad', last_name='Min',
            email='admin@example.com', is_staff=True)
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full')

    def test_staff_save_stamps_confirmations_for_all_filled_departments(self):
        self.client.force_login(self.admin)
        resp = self.client.post(f'/{self.prod.pk}/etap1/', {
            'save': '1',
            'order_updated_status': 'tak',     # SC
            'zero_sample_status': 'tak',       # RD, QL
            'machine_suitable_production_status': 'tak',  # TE (PT), RD
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        cb = self.prod.checklist_before
        self.assertEqual(cb.confirm_sc, self.admin.get_full_name())
        self.assertEqual(cb.confirm_rd, self.admin.get_full_name())
        self.assertEqual(cb.confirm_ql, self.admin.get_full_name())
        self.assertEqual(cb.confirm_te, self.admin.get_full_name())
        # Dział, którego wiersz nie został wypełniony w tym zapisie, nie
        # dostaje potwierdzenia.
        self.assertEqual(cb.confirm_sd, '')

    def test_staff_save_does_not_overwrite_existing_confirmation(self):
        self.client.force_login(self.admin)
        self.client.post(f'/{self.prod.pk}/etap1/', {
            'save': '1', 'order_updated_status': 'tak',
        })
        cb = self.prod.checklist_before
        self.assertEqual(cb.confirm_sc, self.admin.get_full_name())

        other = User.objects.create_user(
            username='other', password='x', first_name='Ot', last_name='Her',
            email='other@example.com', is_staff=True)
        self.client.force_login(other)
        self.client.post(f'/{self.prod.pk}/etap1/', {
            'save': '1', 'order_updated_status': 'nie',
        })
        cb.refresh_from_db()
        self.assertEqual(cb.confirm_sc, self.admin.get_full_name())


class SignatureBoxLiveRevealMarkupTests(TestCase):
    """Miejsce na podpis renderuje się dla każdej roli zespołu - ukryte
    atrybutem hidden dopóki nikt nie jest jeszcze wybrany. Widoczność i
    etykieta są potem dociągane przez JS na podstawie aktualnie wybranej
    osoby w "Zespole", żeby podpis pojawiał się od razu po wyborze, a nie
    dopiero po zapisaniu formularza (patrz _sig_canvas_js.html). Ten pełny
    widok (wszystkie role naraz) widzi już tylko administrator - zwykły
    użytkownik widzi wyłącznie własny box podpisu (patrz
    SignatureBoxOwnOnlyTests), żeby nie widzieć ani nie dawać cudzych
    podpisów."""

    def setUp(self):
        self.sd = _make_user('sduser', 'SD')
        self.admin = _make_user('adminuser', 'IT')
        self.admin.is_staff = True
        self.admin.save()
        self.client.force_login(self.admin)
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full')

    def test_sensory_renders_hidden_box_for_unassigned_roles(self):
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.assertContains(resp, 'data-person-field="person_sd"')
        self.assertContains(resp, 'data-person-field="person_rd"')
        self.assertContains(resp, 'class="col-md-4 col-lg-3 team-sig-box" data-role="SD" data-person-field="person_sd" hidden')

    def test_sensory_box_not_hidden_when_person_already_assigned(self):
        self.prod.person_sd = self.sd
        self.prod.save(update_fields=['person_sd'])
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.assertContains(resp, 'class="col-md-4 col-lg-3 team-sig-box" data-role="SD" data-person-field="person_sd" >')

    def test_packaging_renders_hidden_box_for_unassigned_roles(self):
        resp = self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.assertContains(resp, 'data-person-field="person_pp"')
        self.assertContains(resp, 'class="col-md-4 col-lg-3 team-sig-box" data-role="PP" data-person-field="person_pp" hidden')


class OneTabletSignatureTests(TestCase):
    """"Jeden tablet" - każdy zalogowany użytkownik widzi wszystkie boxy
    podpisów zespołu (nie tylko swój) i może podpisać dowolną rolę, bo cały
    zespół podpisuje się po kolei na tym samym urządzeniu (patrz
    _stage_sig_fields w views.py - bez blokady do własnej tożsamości)."""

    def setUp(self):
        self.sd = _make_user('ownsig_sd', 'SD')
        self.rd = _make_user('ownsig_rd', 'RD')
        self.outsider = _make_user('ownsig_outsider', 'QA')
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full',
            person_sd=self.sd, person_rd=self.rd)

    def test_outsider_sees_all_assigned_signature_boxes(self):
        self.client.force_login(self.outsider)
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.assertContains(
            resp, 'class="col-md-4 col-lg-3 team-sig-box" data-role="SD" data-person-field="person_sd" >')
        self.assertContains(
            resp, 'class="col-md-4 col-lg-3 team-sig-box" data-role="R&amp;D" data-person-field="person_rd" >')

    def test_outsider_can_submit_someone_elses_signature(self):
        # QA (nieprzypisany do żadnej roli w tej produkcji) podpisuje za R&D -
        # dozwolone, bo to jeden wspólny tablet dla całego zespołu.
        self.client.force_login(self.outsider)
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.prod.refresh_from_db()
        sensory_params = self.prod.checklist_after.sensory_params.all()
        self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            'sig_rd': 'data:image/png;base64,rd',
            'sig_sd': 'data:image/png;base64,sd',
            'save': '1',
        })
        ca = self.prod.checklist_after
        ca.refresh_from_db()
        self.assertEqual(ca.sig_rd, 'data:image/png;base64,rd')
        self.assertEqual(ca.sig_sd, 'data:image/png;base64,sd')


class TeamPickerNieDotyczyOptionTests(TestCase):
    """Listy wyboru zespołu (Zespół - sensoryka/pakowanie) mają jawną opcję
    "Nie dotyczy" zamiast neutralnego placeholdera "– wybierz –", żeby dało
    się wprost oznaczyć, że dany dział nie bierze udziału w tej produkcji.
    (Testowane bezpośrednio na formularzu, nie przez HTML odpowiedzi - status
    radio parametrów sensorycznych/pakowania też pokazuje tekst "Nie dotyczy"
    dla wartości "nd", więc sprawdzanie samego HTML nie odróżniłoby obu.)"""

    def test_sensory_person_fields_use_nie_dotyczy_placeholder(self):
        from .forms import ChecklistAfterSensoryForm
        form = ChecklistAfterSensoryForm()
        for name in ('person_sd', 'person_qa', 'person_rd', 'person_te', 'person_ce', 'person_sl'):
            self.assertEqual(form.fields[name].empty_label, 'Nie dotyczy')

    def test_packaging_person_fields_use_tri_state_na_choice(self):
        # Pakowanie jest tri-state (patrz PackagingSignatureGatingTests) -
        # pusty wybór to "---" (nierozstrzygnięte), a "Nie dotyczy" jest
        # osobną, jawną opcją wyboru (wartość 'na').
        from .forms import ChecklistAfterPackagingForm
        form = ChecklistAfterPackagingForm()
        for name in ('person_sd', 'person_pp', 'person_qa', 'person_ql', 'person_ce'):
            self.assertEqual(form.fields[name].empty_label, '---')
            choice_values = dict(form.fields[name].choices)
            self.assertEqual(choice_values.get('na'), 'Nie dotyczy')


class ScopeFieldDeptLockTests(TestCase):
    """Pole 'Zakres produkcji' (scope) w edycji produkcji jest edytowalne
    tylko przez działy R&D i SC."""

    def setUp(self):
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full')

    def _scope_disabled(self, dept):
        from .forms import FirstProductionForm
        user = _make_user(f'scope{dept.lower()}user', dept)
        form = FirstProductionForm(instance=self.prod, user=user)
        return form.fields['scope'].disabled

    def test_rd_can_edit_scope(self):
        self.assertFalse(self._scope_disabled('RD'))

    def test_sc_can_edit_scope(self):
        self.assertFalse(self._scope_disabled('SC'))

    def test_sd_cannot_edit_scope(self):
        self.assertTrue(self._scope_disabled('SD'))


class LabSamplesDeliveredNieDotyczyChoiceTests(TestCase):
    """Pole 'Czy dostarczono próbki do laboratorium?' ma trzecią opcję
    'Nie dotyczy' obok Tak/Nie."""

    def test_model_field_has_nd_choice(self):
        from .models import ChecklistAfter
        choices = dict(ChecklistAfter._meta.get_field('lab_samples_delivered').choices)
        self.assertEqual(choices.get('nd'), 'Nie dotyczy')

    def test_form_field_has_nd_choice(self):
        from .forms import ChecklistAfterSensoryForm
        form = ChecklistAfterSensoryForm()
        values = [c[0] for c in form.fields['lab_samples_delivered'].choices]
        self.assertIn('nd', values)


class SAPExcelNormalizationTests(TestCase):
    """Pomocnicze funkcje normalizujące komórki Excela dla importu SAP
    (liczby bez '.0' na końcu, daty sprowadzone do RRRR-MM-DD)."""

    def test_normalize_cell_strips_trailing_float_zero(self):
        from .views import _normalize_sap_excel_cell
        self.assertEqual(_normalize_sap_excel_cell(11366717.0), '11366717')

    def test_normalize_cell_passes_through_string(self):
        from .views import _normalize_sap_excel_cell
        self.assertEqual(_normalize_sap_excel_cell(' 124886 '), '124886')

    def test_normalize_cell_none_is_empty_string(self):
        from .views import _normalize_sap_excel_cell
        self.assertEqual(_normalize_sap_excel_cell(None), '')

    def test_normalize_date_from_dotted_string(self):
        from .views import _normalize_sap_excel_date
        self.assertEqual(_normalize_sap_excel_date('02.11.2026'), '2026-11-02')

    def test_normalize_date_from_datetime_object(self):
        from .views import _normalize_sap_excel_date
        import datetime
        self.assertEqual(_normalize_sap_excel_date(datetime.datetime(2026, 11, 2)), '2026-11-02')

    def test_normalize_date_from_date_object(self):
        from .views import _normalize_sap_excel_date
        import datetime
        self.assertEqual(_normalize_sap_excel_date(datetime.date(2026, 11, 2)), '2026-11-02')

    def test_extract_from_excel_maps_header_and_skips_blank_rows(self):
        from .views import _extract_sap_data_from_excel
        import openpyxl
        from io import BytesIO
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Zlecenie', 'Materiał', 'Opis/Krótki tekst', 'Data produkcji'])
        ws.append(['11366717', 124886, 'Produkt X QSL', '02.11.2026'])
        ws.append([None, None, None, None])
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        rows = _extract_sap_data_from_excel(buf)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['sap_zlecenie'], '11366717')
        self.assertEqual(rows[0]['sap_material'], '124886')
        self.assertEqual(rows[0]['product_name'], 'Produkt X QSL')
        self.assertEqual(rows[0]['data_produkcji'], '2026-11-02')

    def test_extract_from_excel_maps_sap_export_date_column(self):
        # Eksport z SAP (plik od Marcina) nie ma kolumny "Data produkcji"
        # wprost - ma "Godz. rozp. wg harm." (planowany start wg harmonogramu).
        from .views import _extract_sap_data_from_excel
        import openpyxl
        import datetime
        from io import BytesIO
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Zlecenie', 'Nr materiału', 'Krótki tekst materiału', 'Godz. rozp. wg harm.'])
        ws.append(['11368902', '125523', 'LI CF FFL Yoghurt 30x250gDOY RAC', datetime.datetime(2026, 12, 7)])
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        rows = _extract_sap_data_from_excel(buf)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['sap_zlecenie'], '11368902')
        self.assertEqual(rows[0]['data_produkcji'], '2026-12-07')

    def test_extract_from_excel_skips_summary_rows_with_blank_zlecenie(self):
        # Eksporty z SAP kończą się wierszami podsumowania (sumy ilości, bez
        # numeru zlecenia) - mają zostać pominięte, mimo że inne komórki w
        # tym wierszu nie są puste (więc zwykłe `any(row)` by ich nie odfiltrowało).
        from .views import _extract_sap_data_from_excel
        import openpyxl
        from io import BytesIO
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Zlecenie', 'Nr materiału', 'Krótki tekst materiału', 'Data produkcji'])
        ws.append(['11366717', '124886', 'Produkt X', '02.11.2026'])
        ws.append(['', '', '', '', 30000, 'KG'])
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        rows = _extract_sap_data_from_excel(buf)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['sap_zlecenie'], '11366717')

    def test_extract_from_excel_falls_back_to_column_order_for_unknown_header(self):
        from .views import _extract_sap_data_from_excel
        import openpyxl
        from io import BytesIO
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Col A', 'Col B', 'Col C', 'Col D'])
        ws.append(['11366717', '124886', 'Produkt X', '02.11.2026'])
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        rows = _extract_sap_data_from_excel(buf)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['sap_zlecenie'], '11366717')
        self.assertEqual(rows[0]['data_produkcji'], '2026-11-02')


class SAPExcelImportViewTests(TestCase):
    """Formularz importu SAP z Excela na stronie import_sap - alternatywa dla
    ekstrakcji AI ze screenshotu, współdzieli podgląd/zatwierdzanie wierszy."""

    def setUp(self):
        self.user = _make_user('excelimportuser', 'SD')
        self.client.force_login(self.user)

    def _xlsx_upload(self, rows):
        import openpyxl
        from io import BytesIO
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Zlecenie', 'Materiał', 'Opis/Krótki tekst', 'Data produkcji'])
        for row in rows:
            ws.append(list(row))
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        return SimpleUploadedFile(
            'sap.xlsx', buf.read(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

    def test_excel_upload_shows_extracted_rows_for_review(self):
        xlsx = self._xlsx_upload([
            ('11366717', '124886', 'Netto KM MSR Schoko-Banane', '02.11.2026'),
        ])
        resp = self.client.post('/import-sap/', {'excel_file': xlsx})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, '11366717')
        self.assertContains(resp, '2026-11-02')

    def test_screenshot_form_untouched_when_posting_excel(self):
        # Wysłanie Excela nie powinno próbować walidować/uruchamiać formularza
        # screenshotu (różne pola w request.FILES).
        xlsx = self._xlsx_upload([('11366717', '124886', 'X', '02.11.2026')])
        resp = self.client.post('/import-sap/', {'excel_file': xlsx})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context['form'].is_bound)


class NotificationPoolTests(TestCase):
    """Pula odbiorców zbiorczych powiadomień obejmuje stałą listę adresów
    (NotificationRecipient) ORAZ adresy kont aplikacji, poza tymi jawnie
    wykluczonymi (UserProfile.notify_in_pool=False) i nieaktywnymi kontami."""

    def setUp(self):
        from .models import NotificationRecipient
        self.recipient = NotificationRecipient.objects.create(email='pool@example.com', active=True)
        self.inactive_recipient = NotificationRecipient.objects.create(email='inactivepool@example.com', active=False)
        self.user_in_pool = _make_user('poolsduser', 'SD', email='inpool@example.com')
        self.excluded_user = _make_user('excludeduser', 'SD', email='excluded@example.com')
        self.excluded_user.profile.notify_in_pool = False
        self.excluded_user.profile.save()
        self.inactive_user = _make_user('inactiveuser', 'SD', email='inactiveacct@example.com')
        self.inactive_user.is_active = False
        self.inactive_user.save()

    def test_pool_includes_active_recipient_list(self):
        from .views import _notification_pool_emails
        self.assertIn('pool@example.com', _notification_pool_emails())

    def test_pool_excludes_inactive_recipient(self):
        from .views import _notification_pool_emails
        self.assertNotIn('inactivepool@example.com', _notification_pool_emails())

    def test_pool_includes_account_email_by_default(self):
        from .views import _notification_pool_emails
        self.assertIn('inpool@example.com', _notification_pool_emails())

    def test_pool_excludes_opted_out_user(self):
        from .views import _notification_pool_emails
        self.assertNotIn('excluded@example.com', _notification_pool_emails())

    def test_pool_excludes_inactive_user_account(self):
        from .views import _notification_pool_emails
        self.assertNotIn('inactiveacct@example.com', _notification_pool_emails())


class UserEditNotifyInPoolToggleTests(TestCase):
    """Panel Użytkownicy pozwala wykluczyć konkretną osobę ze zbiorczych
    powiadomień bez usuwania jej konta."""

    def setUp(self):
        self.admin = User.objects.create_user(
            username='poolettoggleadmin', password='x', is_staff=True, email='admin@example.com')
        self.client.force_login(self.admin)
        self.target = _make_user('toggletarget', 'SD')

    def test_unchecking_notify_in_pool_excludes_user(self):
        resp = self.client.post(f'/uzytkownicy/{self.target.pk}/edytuj/', {
            'full_name': 'Target User', 'email': self.target.email,
            'department': 'SD', 'is_active': 'on',
            # is_staff i notify_in_pool pominięte - odznaczone checkboxy.
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        self.target.profile.refresh_from_db()
        self.assertFalse(self.target.profile.notify_in_pool)

    def test_checking_notify_in_pool_keeps_user_included(self):
        self.target.profile.notify_in_pool = False
        self.target.profile.save()
        resp = self.client.post(f'/uzytkownicy/{self.target.pk}/edytuj/', {
            'full_name': 'Target User', 'email': self.target.email,
            'department': 'SD', 'is_active': 'on', 'notify_in_pool': 'on',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        self.target.profile.refresh_from_db()
        self.assertTrue(self.target.profile.notify_in_pool)


class EmailLogPreviewMarkupTests(TestCase):
    """Historia wysyłek pokazuje pełny podgląd (temat, treść, odbiorcy) na
    żądanie, nie tylko ucięty fragment w tabeli."""

    def setUp(self):
        self.admin = User.objects.create_user(
            username='emaillogadmin', password='x', is_staff=True, email='admin2@example.com')
        self.client.force_login(self.admin)
        EmailLog.objects.create(recipient='a@example.com', subject='Temat testowy', body='Treść testowa', success=True)

    def test_log_row_has_preview_button_with_full_data(self):
        resp = self.client.get('/ustawienia/maile/')
        self.assertContains(resp, 'showEmailPreview(this)')
        self.assertContains(resp, 'data-subject="Temat testowy"')
        self.assertContains(resp, 'data-body="Treść testowa"')


class Etap2AcceptanceRDOnlyTests(TestCase):
    """Zatwierdzenie Etapu II (przycisk 'Zatwierdź Etap II') jest dostępne
    tylko dla działu R&D - zapisywanie roboczej checklisty pozostaje
    dostępne dla każdego (z zachowaniem blokad pól wg działu)."""

    def setUp(self):
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full')

    def test_non_rd_cannot_complete_etap2(self):
        sd = _make_user('etap2sduser', 'SD')
        self.client.force_login(sd)
        resp = self.client.post(f'/{self.prod.pk}/etap1/', {'complete': '1'})
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertNotEqual(self.prod.status, 'etap1')

    def test_rd_can_complete_etap2(self):
        rd = _make_user('etap2rduser', 'RD')
        _create_full_checklist_before(self.prod)
        self.client.force_login(rd)
        # Wiersze należące do R&D (zero_sample/production_card) SĄ
        # edytowalne w jego formularzu - brak ich w POST zostałby
        # zinterpretowany jako wyczyszczenie, więc dosyłamy komplet.
        resp = self.client.post(f'/{self.prod.pk}/etap1/', {'complete': '1', **_FULL_CHECKLIST_BEFORE_STATUS})
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.status, 'etap1')

    def test_non_rd_can_still_save_draft(self):
        sd = _make_user('etap2sduser2', 'SD')
        self.client.force_login(sd)
        resp = self.client.post(f'/{self.prod.pk}/etap1/', {'save': '1'})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(ChecklistBefore.objects.filter(production=self.prod).exists())

    def test_button_disabled_in_template_for_non_rd(self):
        sd = _make_user('etap2sduser3', 'SD')
        self.client.force_login(sd)
        resp = self.client.get(f'/{self.prod.pk}/etap1/')
        self.assertContains(resp, 'Zatwierdzenie Etapu II jest dostępne tylko dla działów R&amp;D i PP')


class ProductionDateConfirmationTests(TestCase):
    """Potwierdzenie daty produkcji przez dział Planowania (SC) blokuje
    dalszą edycję pola i wysyła powiadomienie do puli."""

    def setUp(self):
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full', data_produkcji=date(2026, 12, 1))

    def test_sc_can_confirm_date(self):
        sc = _make_user('confirmscuser', 'SC')
        self.client.force_login(sc)
        resp = self.client.post(f'/{self.prod.pk}/potwierdz-date/')
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertIsNotNone(self.prod.data_confirmed_at)

    def test_non_sc_cannot_confirm_date(self):
        sd = _make_user('confirmsduser', 'SD')
        self.client.force_login(sd)
        resp = self.client.post(f'/{self.prod.pk}/potwierdz-date/')
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertIsNone(self.prod.data_confirmed_at)

    def test_confirmation_sends_pool_notification(self):
        from .models import NotificationRecipient
        NotificationRecipient.objects.create(email='pooldate@example.com', active=True)
        sc = _make_user('confirmscuser2', 'SC')
        self.client.force_login(sc)
        self.client.post(f'/{self.prod.pk}/potwierdz-date/')
        self.assertTrue(any('pooldate@example.com' in m.to for m in mail.outbox))

    def test_date_field_locked_after_confirmation(self):
        from .forms import FirstProductionForm
        sc = _make_user('confirmscuser3', 'SC')
        self.client.force_login(sc)
        self.client.post(f'/{self.prod.pk}/potwierdz-date/')
        self.prod.refresh_from_db()
        sd = _make_user('confirmsduser2', 'SD')
        form = FirstProductionForm(instance=self.prod, user=sd)
        self.assertTrue(form.fields['data_produkcji'].disabled)

    def test_staff_can_still_edit_date_after_confirmation(self):
        from .forms import FirstProductionForm
        sc = _make_user('confirmscuser4', 'SC')
        self.client.force_login(sc)
        self.client.post(f'/{self.prod.pk}/potwierdz-date/')
        self.prod.refresh_from_db()
        admin = User.objects.create_user(username='confirmdateadmin', password='x', is_staff=True)
        form = FirstProductionForm(instance=self.prod, user=admin)
        self.assertFalse(form.fields['data_produkcji'].disabled)

    def test_sc_can_still_edit_date_after_confirmation(self):
        # SC sam potwierdza datę, więc sam może ją też skorygować mimo
        # blokady - patrz FirstProductionForm.__init__ (item #1).
        from .forms import FirstProductionForm
        sc = _make_user('confirmscuser5', 'SC')
        self.client.force_login(sc)
        self.client.post(f'/{self.prod.pk}/potwierdz-date/')
        self.prod.refresh_from_db()
        form = FirstProductionForm(instance=self.prod, user=sc)
        self.assertFalse(form.fields['data_produkcji'].disabled)

    def test_editing_confirmed_date_sends_notification_email(self):
        sc = _make_user('confirmscuser6', 'SC')
        self.client.force_login(sc)
        self.client.post(f'/{self.prod.pk}/potwierdz-date/')
        self.prod.refresh_from_db()
        mail.outbox.clear()
        resp = self.client.post(f'/{self.prod.pk}/edytuj/', {
            'sap_zlecenie': self.prod.sap_zlecenie, 'sap_material': self.prod.sap_material,
            'product_name': self.prod.product_name, 'scope': self.prod.scope,
            'data_produkcji': '2026-12-05',
        })
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.data_produkcji, date(2026, 12, 5))
        sent = [m for m in mail.outbox if 'Zmieniono datę produkcji' in m.subject]
        self.assertEqual(len(sent), 1)

    def test_saving_without_changing_date_sends_no_email(self):
        sc = _make_user('confirmscuser7', 'SC')
        self.client.force_login(sc)
        self.client.post(f'/{self.prod.pk}/potwierdz-date/')
        self.prod.refresh_from_db()
        mail.outbox.clear()
        resp = self.client.post(f'/{self.prod.pk}/edytuj/', {
            'sap_zlecenie': self.prod.sap_zlecenie, 'sap_material': self.prod.sap_material,
            'product_name': self.prod.product_name, 'scope': self.prod.scope,
            'data_produkcji': self.prod.data_produkcji.isoformat(),
        })
        self.assertEqual(resp.status_code, 302)
        sent = [m for m in mail.outbox if 'Zmieniono datę produkcji' in m.subject]
        self.assertEqual(len(sent), 0)


class StageAcceptorOnlyTests(TestCase):
    """Zatwierdzenie checklisty sensoryki/pakowania (przejście do kolejnego
    etapu) jest dostępne tylko dla osoby wskazanej jako akceptująca tę
    produkcję - zapisywanie roboczej checklisty pozostaje dostępne dla
    każdego."""

    def setUp(self):
        self.acceptor = _make_user('stageacceptor', 'SD')
        self.other = _make_user('stageother', 'SD')
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full', acceptor=self.acceptor)

    def _sensory_params(self):
        self.prod.refresh_from_db()
        return self.prod.checklist_after.sensory_params.all()

    def test_non_acceptor_cannot_accept_sensory(self):
        self.client.force_login(self.other)
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        sensory_params = self._sensory_params()
        resp = self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            'next': '1',
        })
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertIsNone(self.prod.checklist_after.sensory_completed_at)

    def test_non_acceptor_can_still_save_draft_sensory(self):
        self.client.force_login(self.other)
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        sensory_params = self._sensory_params()
        resp = self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            'save': '1',
        })
        self.assertEqual(resp.status_code, 302)

    def test_acceptor_can_accept_sensory(self):
        self.client.force_login(self.acceptor)
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        sensory_params = self._sensory_params()
        resp = self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            **_formset_status_fields('sensory', sensory_params),
            'next': '1',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        self.prod.refresh_from_db()
        self.assertIsNotNone(self.prod.checklist_after.sensory_completed_at)

    def test_non_acceptor_cannot_accept_packaging(self):
        # Pakowanie dodatkowo dopuszcza PP/CE/SD (patrz
        # test_sd_pp_ce_can_accept_packaging_without_being_acceptor) - do
        # sprawdzenia blokady dla kogoś naprawdę spoza tej grupy używamy QA.
        self.prod.scope = 'packaging'
        self.prod.save()
        ineligible = _make_user('stageineligible', 'QA')
        self.client.force_login(ineligible)
        self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.prod.refresh_from_db()
        packaging_items = self.prod.checklist_after.packaging_items.all()
        resp = self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(packaging_items.count()),
            'packaging-INITIAL_FORMS': str(packaging_items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(packaging_items)},
            'complete': '1',
        })
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertNotEqual(self.prod.status, 'etap2')

    def test_sd_pp_ce_can_accept_packaging_without_being_acceptor(self):
        for dept in ('SD', 'PP', 'CE'):
            with self.subTest(dept=dept):
                prod = FirstProduction.objects.create(
                    sap_zlecenie=f'pkg-{dept}', product_name='Y', scope='packaging',
                    acceptor=self.acceptor)
                user = _make_user(f'pkgdept{dept.lower()}', dept)
                self.client.force_login(user)
                self.client.get(f'/{prod.pk}/etap2/pakowanie/')
                prod.refresh_from_db()
                packaging_items = prod.checklist_after.packaging_items.all()
                _mark_packaging_na(prod)
                resp = self.client.post(f'/{prod.pk}/etap2/pakowanie/', {
                    'packaging-TOTAL_FORMS': str(packaging_items.count()),
                    'packaging-INITIAL_FORMS': str(packaging_items.count()),
                    **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(packaging_items)},
                    **_formset_status_fields('packaging', packaging_items),
                    **_PACKAGING_ALL_NA,
                    'complete': '1',
                })
                self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
                prod.refresh_from_db()
                self.assertEqual(prod.status, 'etap2')

    def test_acceptor_can_accept_packaging(self):
        self.prod.scope = 'packaging'
        self.prod.save()
        self.client.force_login(self.acceptor)
        self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.prod.refresh_from_db()
        packaging_items = self.prod.checklist_after.packaging_items.all()
        _mark_packaging_na(self.prod)
        resp = self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(packaging_items.count()),
            'packaging-INITIAL_FORMS': str(packaging_items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(packaging_items)},
            **_formset_status_fields('packaging', packaging_items),
            **_PACKAGING_ALL_NA,
            'complete': '1',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.status, 'etap2')

    def test_no_acceptor_blocks_everyone_except_staff(self):
        prod = FirstProduction.objects.create(sap_zlecenie='2', product_name='Y', scope='full')
        self.client.force_login(self.other)
        self.client.get(f'/{prod.pk}/etap2/sensoryczne/')
        sensory_params = prod.checklist_after.sensory_params.all()
        resp = self.client.post(f'/{prod.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            'next': '1',
        })
        self.assertEqual(resp.status_code, 302)
        prod.refresh_from_db()
        self.assertIsNone(prod.checklist_after.sensory_completed_at)


class DashboardScopeColumnTests(TestCase):
    """Dashboard pokazuje 'Zakres produkcji' jako osobną kolumnę."""

    def setUp(self):
        self.user = _make_user('dashuser', 'SD')
        self.client.force_login(self.user)

    def test_dashboard_shows_scope_column(self):
        FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='packaging')
        resp = self.client.get('/')
        self.assertContains(resp, 'Zakres')
        self.assertContains(resp, 'Tylko pakowanie')


class Etap2AcceptancePPTests(TestCase):
    """Zatwierdzenie Etapu II jest dostępne dla R&D i dodatkowo dla PP."""

    def setUp(self):
        self.prod = FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='full')

    def test_pp_can_complete_etap2(self):
        pp = _make_user('etap2ppuser', 'PP')
        _create_full_checklist_before(self.prod)
        self.client.force_login(pp)
        # Wiersz należący do PP (machine_suitable) JEST edytowalny w jego
        # formularzu - brak go w POST zostałby zinterpretowany jako
        # wyczyszczenie, więc dosyłamy komplet.
        resp = self.client.post(f'/{self.prod.pk}/etap1/', {'complete': '1', **_FULL_CHECKLIST_BEFORE_STATUS})
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.status, 'etap1')

    def test_other_dept_still_cannot_complete_etap2(self):
        sd = _make_user('etap2ppsduser', 'SD')
        self.client.force_login(sd)
        resp = self.client.post(f'/{self.prod.pk}/etap1/', {'complete': '1'})
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertNotEqual(self.prod.status, 'etap1')


class RDFullTeamAccessTests(TestCase):
    """"Jeden tablet" - wszystkie role w zespole (sensoryka i pakowanie, w tym
    Sprzedaż Lubeck w sensoryce) są edytowalne przez każdego, niezależnie od
    działu, bo cały zespół podpisuje się po kolei na tym samym urządzeniu."""

    def setUp(self):
        self.rd = _make_user('rdteamuser', 'RD')
        self.prod = FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='full')

    def test_sensory_team_fields_not_disabled_for_any_dept(self):
        from .forms import ChecklistAfterSensoryForm
        qa = _make_user('rdteamqauser', 'QA')
        for user in (self.rd, qa):
            form = ChecklistAfterSensoryForm(production=self.prod)
            for name in ('person_sd', 'person_qa', 'person_rd', 'person_te', 'person_ce', 'person_sl'):
                self.assertFalse(form.fields[name].disabled, f'{name} dla {user.username}')

    def test_packaging_team_fields_not_disabled_for_any_dept(self):
        from .forms import ChecklistAfterPackagingForm
        qa = _make_user('rdteampackqauser', 'QA')
        for user in (self.rd, qa):
            form = ChecklistAfterPackagingForm(production=self.prod)
            for name in ('person_sd', 'person_pp', 'person_qa', 'person_ql', 'person_ce'):
                self.assertFalse(form.fields[name].disabled, f'{name} dla {user.username}')

    def test_rd_can_set_sl_via_sensory_view(self):
        sl = _make_user('rdteamsl', 'SL')
        self.client.force_login(self.rd)
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        sensory_params = self.prod.checklist_after.sensory_params.all()
        self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            'person_sl': str(sl.pk),
            'save': '1',
        })
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.person_sl_id, sl.pk)


class SensoryRDAcceptTests(TestCase):
    """R&D może zaakceptować sensorykę i przejść do pakowania bez bycia
    formalnie wskazanym jako akceptujący - R&D nie jest jednak w gronie
    dodatkowych działów uprawnionych do zatwierdzenia pakowania (akceptujący,
    PP, CE, SD - patrz StageAcceptorOnlyTests)."""

    def setUp(self):
        self.rd = _make_user('sensoryrduser', 'RD')
        self.prod = FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='full')

    def _sensory_params(self):
        self.prod.refresh_from_db()
        return self.prod.checklist_after.sensory_params.all()

    def test_rd_can_accept_sensory_without_being_acceptor(self):
        self.client.force_login(self.rd)
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        sensory_params = self._sensory_params()
        resp = self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            **_formset_status_fields('sensory', sensory_params),
            'next': '1',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        self.prod.refresh_from_db()
        self.assertIsNotNone(self.prod.checklist_after.sensory_completed_at)

    def test_rd_cannot_accept_packaging_without_being_acceptor(self):
        self.prod.scope = 'packaging'
        self.prod.save()
        self.client.force_login(self.rd)
        self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.prod.refresh_from_db()
        packaging_items = self.prod.checklist_after.packaging_items.all()
        resp = self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(packaging_items.count()),
            'packaging-INITIAL_FORMS': str(packaging_items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(packaging_items)},
            'complete': '1',
        })
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertNotEqual(self.prod.status, 'etap2')


class SLRemovedFromPackagingTests(TestCase):
    """Sprzedaż Lubeck (wybór osoby i zdjęcie) bierze udział tylko w
    sensoryce - nie jest już częścią checklisty pakowania."""

    def test_packaging_form_has_no_sl_fields(self):
        from .forms import ChecklistAfterPackagingForm
        form = ChecklistAfterPackagingForm()
        self.assertNotIn('person_sl', form.fields)
        self.assertNotIn('photo_sl', form.fields)

    def test_sensory_form_still_has_sl_fields(self):
        from .forms import ChecklistAfterSensoryForm
        form = ChecklistAfterSensoryForm()
        self.assertIn('person_sl', form.fields)
        self.assertIn('photo_sl', form.fields)


class ImportSapEditablePreviewTests(TestCase):
    """Komórki w tabeli podglądu importu SAP (zlecenie/materiał/opis/data)
    są edytowalne - błąd odczytu (AI albo Excel) da się poprawić na miejscu
    przed zatwierdzeniem, bez wgrywania pliku jeszcze raz."""

    def setUp(self):
        self.user = _make_user('importeditableuser', 'SD')
        self.client.force_login(self.user)

    def _xlsx_upload(self, rows):
        import openpyxl
        from io import BytesIO
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Zlecenie', 'Materiał', 'Opis/Krótki tekst', 'Data produkcji'])
        for row in rows:
            ws.append(list(row))
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        return SimpleUploadedFile(
            'sap.xlsx', buf.read(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

    def test_preview_rows_render_as_editable_inputs(self):
        xlsx = self._xlsx_upload([('11366717', '124886', 'Produkt X', '02.11.2026')])
        resp = self.client.post('/import-sap/', {'excel_file': xlsx})
        self.assertEqual(resp.status_code, 200)
        for field in ('sap_zlecenie', 'sap_material', 'product_name', 'data_produkcji'):
            self.assertContains(resp, f'data-field="{field}"')
        self.assertContains(resp, 'row-edit-input')
        self.assertContains(resp, 'value="11366717"')
        self.assertContains(resp, 'value="124886"')
        self.assertContains(resp, 'value="Produkt X"')
        self.assertContains(resp, 'value="2026-11-02"')


class PostReleaseChecklistTests(TestCase):
    """Etap V - Zwolnienie do sprzedaży: opcjonalny, niezależny krok po
    Etapie IV, dostępny tylko dla SD, wysyła mail po zapisaniu (item #8)."""

    def setUp(self):
        self.sd = _make_user('postrelsd', 'SD')
        self.other = _make_user('postrelother', 'QA')
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full', status='zwolniona')

    def test_blocked_before_release(self):
        prod = FirstProduction.objects.create(sap_zlecenie='2', product_name='Y', scope='full')
        self.client.force_login(self.sd)
        resp = self.client.get(f'/{prod.pk}/etap4/')
        self.assertRedirects(resp, f'/{prod.pk}/')

    def test_non_sd_cannot_access(self):
        self.client.force_login(self.other)
        resp = self.client.get(f'/{self.prod.pk}/etap4/')
        self.assertRedirects(resp, f'/{self.prod.pk}/')

    def test_sd_can_submit_and_email_is_sent(self):
        self.client.force_login(self.sd)
        resp = self.client.post(f'/{self.prod.pk}/etap4/', {
            'sluza_status': 'tak', 'final_acceptance_status': 'tak',
        })
        self.assertEqual(resp.status_code, 302)
        pr = self.prod.post_release_checklist
        self.assertIsNotNone(pr.completed_at)
        self.assertEqual(pr.completed_by, self.sd)
        sent = [m for m in mail.outbox if 'Zwolnienie do sprzedaży' in m.subject]
        self.assertEqual(len(sent), 1)
        self.assertIn('Tak', sent[0].body)

    def test_independent_of_other_stages(self):
        # Opcjonalny i niezależny - dostępny samodzielnie, gdy tylko
        # produkcja jest zwolniona, niezależnie od reszty checklist.
        self.client.force_login(self.sd)
        resp = self.client.get(f'/{self.prod.pk}/etap4/')
        self.assertEqual(resp.status_code, 200)

    def test_page_shows_new_stage_name_and_questions(self):
        self.client.force_login(self.sd)
        resp = self.client.get(f'/{self.prod.pk}/etap4/')
        self.assertContains(resp, 'Etap V – Zwolnienie do sprzedaży')
        self.assertContains(resp, 'Czy kartony są dostarczone do śluzy?')
        self.assertContains(resp, 'Finalna akceptacja?')


class ZmianyRequiredTests(TestCase):
    """Pole 'Zmiana' jest obowiązkowe - ale tylko dla działu, który je
    faktycznie edytuje (SD/admin); dla innych działów pole jest zablokowane
    (patrz PRODUCTION_FIELD_DEPT_LOCKS), więc wymaganie go ich nie blokuje."""

    def setUp(self):
        self.sd = _make_user('zmianysd', 'SD')
        self.rd = _make_user('zmianyrd', 'RD')
        self.admin = User.objects.create_user(username='zmianyadmin', password='x', is_staff=True)

    def test_sd_cannot_create_without_zmiany(self):
        self.client.force_login(self.sd)
        resp = self.client.post('/nowa/', {
            'sap_zlecenie': '1', 'sap_material': '2', 'product_name': 'X', 'scope': 'full',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIn('zmiany', resp.context['form'].errors)
        self.assertFalse(FirstProduction.objects.filter(sap_zlecenie='1').exists())

    def test_sd_can_create_with_zmiany(self):
        self.client.force_login(self.sd)
        resp = self.client.post('/nowa/', {
            'sap_zlecenie': '1', 'sap_material': '2', 'product_name': 'X', 'scope': 'full',
            'zmiany': '2 zmiany',
        })
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(FirstProduction.objects.get(sap_zlecenie='1').zmiany, '2 zmiany')

    def test_rd_not_blocked_by_missing_zmiany(self):
        # RD nie edytuje 'zmiany' (pole zablokowane dla niego) - brak wartości
        # nie blokuje zapisu, SD uzupełni je później.
        self.client.force_login(self.rd)
        resp = self.client.post('/nowa/', {
            'sap_zlecenie': '1', 'sap_material': '2', 'product_name': 'X', 'scope': 'full',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)

    def test_admin_must_also_provide_zmiany(self):
        self.client.force_login(self.admin)
        resp = self.client.post('/nowa/', {
            'sap_zlecenie': '1', 'sap_material': '2', 'product_name': 'X', 'scope': 'full',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIn('zmiany', resp.context['form'].errors)


class ChecklistBeforeEanUmkRowsTests(TestCase):
    """Nowe wiersze checklisty przed produkcją: EAN - etykieta, EAN - karton,
    Etykieta UMK - nadzorowane przez SD, wliczane do kompletności (item #4)."""

    def setUp(self):
        self.sd = _make_user('eanumksd', 'SD')
        self.rd = _make_user('eanumkrd', 'RD')
        self.prod = FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='full')

    def test_sd_can_fill_ean_and_umk_rows(self):
        # EAN - karton ma znaczenie tylko, gdy jest etykieta na karton
        # zbiorczy (patrz EanKartonHiddenWithoutCollectiveLabelTests) - stąd
        # collective_label_status='tak' tutaj, żeby 'nie' faktycznie się zapisało.
        self.client.force_login(self.sd)
        self.client.post(f'/{self.prod.pk}/etap1/', {
            'packaging_line': '', 'ean_etykieta_status': 'tak', 'collective_label_status': 'tak',
            'ean_karton_status': 'nie', 'etykieta_umk_status': 'nd',
        })
        cb = self.prod.checklist_before
        self.assertEqual(cb.ean_etykieta_status, 'tak')
        self.assertEqual(cb.ean_karton_status, 'nie')
        self.assertEqual(cb.etykieta_umk_status, 'nd')

    def test_rd_cannot_write_ean_rows(self):
        self.client.force_login(self.rd)
        self.client.post(f'/{self.prod.pk}/etap1/', {
            'packaging_line': '', 'ean_etykieta_status': 'tak',
        })
        cb = self.prod.checklist_before
        self.assertEqual(cb.ean_etykieta_status, '')

    def test_complete_blocked_when_only_ean_missing(self):
        admin = User.objects.create_user(username='eanumkadmin', password='x', is_staff=True)
        self.client.force_login(admin)
        data = dict(_FULL_CHECKLIST_BEFORE_STATUS)
        data.pop('ean_etykieta_status')
        self.client.post(f'/{self.prod.pk}/etap1/', {'packaging_line': '', **data, 'complete': '1'})
        self.prod.refresh_from_db()
        self.assertNotEqual(self.prod.status, 'etap1')


class EanKartonForcedNieDotyczyTests(TestCase):
    """EAN - karton ma sens tylko, gdy jest etykieta na karton zbiorczy -
    jeśli 'Etykieta na karton zbiorczy' nie jest 'Tak', EAN - karton jest
    wymuszane na 'Nie dotyczy' niezależnie od tego, co przyszło w POST."""

    def setUp(self):
        self.admin = User.objects.create_user(username='eankartonadmin', password='x', is_staff=True)
        self.prod = FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='full')
        self.client.force_login(self.admin)

    def test_ean_karton_forced_nd_when_collective_label_not_tak(self):
        self.client.post(f'/{self.prod.pk}/etap1/', {
            'packaging_line': '', 'collective_label_status': 'nie', 'ean_karton_status': 'tak',
        })
        cb = self.prod.checklist_before
        self.assertEqual(cb.ean_karton_status, 'nd')

    def test_ean_karton_forced_nd_when_collective_label_blank(self):
        self.client.post(f'/{self.prod.pk}/etap1/', {
            'packaging_line': '', 'ean_karton_status': 'tak',
        })
        cb = self.prod.checklist_before
        self.assertEqual(cb.ean_karton_status, 'nd')

    def test_ean_karton_kept_when_collective_label_tak(self):
        self.client.post(f'/{self.prod.pk}/etap1/', {
            'packaging_line': '', 'collective_label_status': 'tak', 'ean_karton_status': 'nie',
        })
        cb = self.prod.checklist_before
        self.assertEqual(cb.ean_karton_status, 'nie')


class ChecklistBeforePwprManualRowAndDateFormatLabelTests(TestCase):
    """Brakujący wiersz 'Uwaga ustaw PWPR ręcznie (w przypadku odroczenia
    produkcji)' (był już w PDF jako statyczny, niewypełnialny) oraz pełna
    nazwa 'Format daty i poprawność daty' (było tylko 'Format daty')."""

    def setUp(self):
        self.sd = _make_user('pwprmanualsd', 'SD')
        self.sc = _make_user('pwprmanualsc', 'SC')
        self.prod = FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='full')

    def test_checklist_before_shows_pwpr_manual_row(self):
        self.client.force_login(self.sd)
        resp = self.client.get(f'/{self.prod.pk}/etap1/')
        self.assertContains(resp, 'Uwaga ustaw PWPR ręcznie (w przypadku odroczenia produkcji)')

    def test_checklist_before_shows_full_date_format_label(self):
        self.client.force_login(self.sd)
        resp = self.client.get(f'/{self.prod.pk}/etap1/')
        self.assertContains(resp, 'Format daty i poprawność daty')

    def test_sc_can_fill_pwpr_manual_row(self):
        self.client.force_login(self.sc)
        self.client.post(f'/{self.prod.pk}/etap1/', {
            'packaging_line': '', 'pwpr_manual_status': 'tak', 'pwpr_manual_uwagi': 'Odroczono',
        })
        cb = self.prod.checklist_before
        self.assertEqual(cb.pwpr_manual_status, 'tak')
        self.assertEqual(cb.pwpr_manual_uwagi, 'Odroczono')

    def test_sd_cannot_write_pwpr_manual_row(self):
        self.client.force_login(self.sd)
        self.client.post(f'/{self.prod.pk}/etap1/', {
            'packaging_line': '', 'pwpr_manual_status': 'tak',
        })
        cb = self.prod.checklist_before
        self.assertEqual(cb.pwpr_manual_status, '')

    def test_complete_blocked_when_only_pwpr_manual_missing(self):
        admin = User.objects.create_user(username='pwprmanualadmin', password='x', is_staff=True)
        self.client.force_login(admin)
        data = dict(_FULL_CHECKLIST_BEFORE_STATUS)
        data.pop('pwpr_manual_status')
        self.client.post(f'/{self.prod.pk}/etap1/', {'packaging_line': '', **data, 'complete': '1'})
        self.prod.refresh_from_db()
        self.assertNotEqual(self.prod.status, 'etap1')

    def test_pdf_etap1_shows_pwpr_manual_value(self):
        from django.template.loader import render_to_string
        from .models import ChecklistBefore
        cb = ChecklistBefore.objects.create(
            production=self.prod, pwpr_manual_status='tak', pwpr_manual_uwagi='Odroczono',
        )
        html = render_to_string('productions/pdf/etap1.html', {'production': self.prod, 'cb': cb})
        self.assertIn('Odroczono', html)


class PackagingItemChoicesTests(TestCase):
    """Checklista pakowania: usunięte pozycje (Logo/Skład receptury/
    Wypełnienie) znikają, nowe (zgodność z próbką/protokołem, numery SAP
    materiałów opakowaniowych, EAN w 3 wariantach) się pojawiają."""

    def setUp(self):
        self.admin = User.objects.create_user(username='pkgchoicesadmin', password='x', is_staff=True)
        self.prod = FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='full')
        self.client.force_login(self.admin)
        self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.prod.refresh_from_db()

    def test_removed_items_are_gone(self):
        items = set(self.prod.checklist_after.packaging_items.values_list('item', flat=True))
        self.assertFalse(items & {'logo', 'sklad_receptury', 'wypelnienie', 'ean'})

    def test_new_items_are_present(self):
        items = set(self.prod.checklist_after.packaging_items.values_list('item', flat=True))
        expected = {
            'zgodny_wzorcowa', 'zgodny_protokol', 'sap_folia', 'sap_kartonik', 'sap_kubeczek',
            'sap_wieko', 'sap_platynka', 'sap_etykieta', 'sap_toper',
            'ean_folia', 'ean_etykieta', 'ean_karton', 'mhd_pd',
        }
        self.assertTrue(expected.issubset(items))


class PackagingItemPhotoTests(TestCase):
    """Zdjęcie + Produkt - jedyna pozycja checklisty pakowania z własnym
    zdjęciem, dołączanym do PDF-u i maila ze zwolnieniem."""

    def setUp(self):
        self.admin = User.objects.create_user(username='pkgphotoadmin', password='x', is_staff=True)
        self.prod = FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='full')
        self.client.force_login(self.admin)
        self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.prod.refresh_from_db()

    def _item(self):
        return self.prod.checklist_after.packaging_items.get(item='zdjecie_produkt')

    def test_uploading_photo_saves_it_on_the_right_item(self):
        item = self._item()
        photo = SimpleUploadedFile('produkt.png', _1PX_PNG, content_type='image/png')
        packaging_items = self.prod.checklist_after.packaging_items.all()
        self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', {
            'packaging-TOTAL_FORMS': str(packaging_items.count()),
            'packaging-INITIAL_FORMS': str(packaging_items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(packaging_items)},
            f'packaging-{list(packaging_items).index(item)}-photo': photo,
        })
        item.refresh_from_db()
        self.assertTrue(item.photo)

    def test_photo_attached_to_release_email(self):
        from .pdf_views import _linked_checklist_data
        item = self._item()
        item.photo = SimpleUploadedFile('produkt.png', _1PX_PNG, content_type='image/png')
        item.save()
        data = _linked_checklist_data(self.prod)
        names = [a[0] for a in data['photo_attachments']]
        self.assertTrue(any('produkt' in n for n in names))


class GalleryArchivingTests(TestCase):
    """Zdjęcia zapisywane w checklistach trafiają automatycznie do galerii
    aplikacji (ProductionPhoto) - patrz _archive_production_photo."""

    def setUp(self):
        self.admin = User.objects.create_user(username='galleryadmin', password='x', is_staff=True)
        self.prod = FirstProduction.objects.create(sap_zlecenie='125129', product_name='Produkt X', scope='full')
        self.client.force_login(self.admin)

    def test_sl_photo_is_archived(self):
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.prod.refresh_from_db()
        sensory_params = self.prod.checklist_after.sensory_params.all()
        photo = SimpleUploadedFile('sl.png', _1PX_PNG, content_type='image/png')
        self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            'photo_sl': photo,
            'save': '1',
        })
        self.assertEqual(ProductionPhoto.objects.filter(production=self.prod, kind='sl').count(), 1)

    def test_packaging_product_photo_is_archived(self):
        self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.prod.refresh_from_db()
        item = self.prod.checklist_after.packaging_items.get(item='zdjecie_produkt')
        item.photo = SimpleUploadedFile('produkt.png', _1PX_PNG, content_type='image/png')
        item.save()
        self.assertEqual(ProductionPhoto.objects.filter(production=self.prod, kind='product').count(), 1)

    def test_resaving_without_changing_photo_does_not_duplicate(self):
        self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.prod.refresh_from_db()
        pkg_item = self.prod.checklist_after.packaging_items.get(item='zdjecie_produkt')
        pkg_item.photo = SimpleUploadedFile('produkt.png', _1PX_PNG, content_type='image/png')
        pkg_item.save()
        pkg_item.uwagi = 'bez zmiany zdjęcia'
        pkg_item.save()
        self.assertEqual(ProductionPhoto.objects.filter(production=self.prod, kind='product').count(), 1)

    def test_deleting_production_keeps_gallery_entry(self):
        self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.prod.refresh_from_db()
        pkg_item = self.prod.checklist_after.packaging_items.get(item='zdjecie_produkt')
        pkg_item.photo = SimpleUploadedFile('produkt.png', _1PX_PNG, content_type='image/png')
        pkg_item.save()
        self.prod.delete()
        photo = ProductionPhoto.objects.get(kind='product')
        self.assertIsNone(photo.production)
        self.assertEqual(photo.sap_zlecenie, '125129')


class PhotoGalleryViewTests(TestCase):
    """Widok /galeria/ - lista, filtry, usuwanie tylko dla admina."""

    def setUp(self):
        self.user = _make_user('galleryviewuser', 'SD')
        self.admin = User.objects.create_user(username='galleryviewadmin', password='x', is_staff=True)
        self.prod = FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='full')
        self.photo = ProductionPhoto.objects.create(
            image='gallery/test.png', production=self.prod, kind='product',
            sap_zlecenie='1', product_name='X',
        )

    def test_logged_in_user_sees_gallery(self):
        self.client.force_login(self.user)
        resp = self.client.get('/galeria/')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, '1')

    def test_filter_by_kind(self):
        self.client.force_login(self.user)
        resp = self.client.get('/galeria/', {'kind': 'sl'})
        self.assertNotContains(resp, 'gallery/test.png')

    def test_non_admin_cannot_delete(self):
        self.client.force_login(self.user)
        resp = self.client.post(f'/galeria/{self.photo.pk}/usun/')
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(ProductionPhoto.objects.filter(pk=self.photo.pk).exists())

    def test_admin_can_delete(self):
        self.client.force_login(self.admin)
        resp = self.client.post(f'/galeria/{self.photo.pk}/usun/')
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(ProductionPhoto.objects.filter(pk=self.photo.pk).exists())


class ChecklistHeaderShowsBasicInfoTests(TestCase):
    """Checklisty Etapu II/III mają pokazywać typ, layout i zmianę (podstawowe
    dane produkcji) podczas ich uzupełniania."""

    def setUp(self):
        self.sd = _make_user('headerinfosd', 'SD')
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='1', product_name='X', scope='full',
            typ_produkcji='A', layout='BMC', zmiany='2 zmiany',
        )
        self.client.force_login(self.sd)

    def test_checklist_before_shows_basic_info(self):
        resp = self.client.get(f'/{self.prod.pk}/etap1/')
        self.assertContains(resp, 'BMC')
        self.assertContains(resp, '2 zmiany')

    def test_checklist_sensory_shows_basic_info(self):
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.assertContains(resp, 'BMC')
        self.assertContains(resp, '2 zmiany')

    def test_checklist_packaging_shows_basic_info(self):
        self.prod.scope = 'packaging'
        self.prod.fert_number = 'F1'
        self.prod.recipe = 'R1'
        self.prod.save()
        resp = self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.assertContains(resp, 'BMC')
        self.assertContains(resp, '2 zmiany')


class DaneSapLockedOnEditTests(TestCase):
    """Dane SAP (Zlecenie, Nr materiału, Nazwa produktu) są niezmienne po
    utworzeniu produkcji - zablokowane w edycji bez wyjątku, także dla
    admina."""

    def setUp(self):
        self.admin = User.objects.create_user(username='sapadmin', password='x', is_staff=True)
        self.prod = FirstProduction.objects.create(
            sap_zlecenie='111', sap_material='222', product_name='Original', scope='full')
        self.client.force_login(self.admin)

    def test_fields_disabled_for_admin_on_edit(self):
        resp = self.client.get(f'/{self.prod.pk}/edytuj/')
        for field_name in ('sap_zlecenie', 'sap_material', 'product_name'):
            self.assertTrue(resp.context['form'].fields[field_name].disabled)

    def test_fields_not_disabled_on_create(self):
        from .forms import FirstProductionForm
        form = FirstProductionForm(user=self.admin)
        for field_name in ('sap_zlecenie', 'sap_material', 'product_name'):
            self.assertFalse(form.fields[field_name].disabled)

    def test_posting_new_values_is_ignored(self):
        self.client.post(f'/{self.prod.pk}/edytuj/', {
            'sap_zlecenie': '999', 'sap_material': '888', 'product_name': 'Changed',
            'scope': 'full', 'acceptor': '',
        })
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.sap_zlecenie, '111')
        self.assertEqual(self.prod.sap_material, '222')
        self.assertEqual(self.prod.product_name, 'Original')


class EtykietaUmkSapRenameTests(TestCase):
    """"Etykieta UMK" zamienia się miejscem z "Etykietą na karton zbiorczy" i
    dostaje nową nazwę "Etykieta UMK - SAP" (checklista przed produkcją i
    PDF Etapu I)."""

    def setUp(self):
        self.sd = _make_user('etykietasd', 'SD')
        self.client.force_login(self.sd)
        self.prod = FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='full')

    def test_checklist_before_shows_renamed_row(self):
        resp = self.client.get(f'/{self.prod.pk}/etap1/')
        self.assertContains(resp, 'Etykieta UMK - SAP')
        self.assertContains(resp, 'Etykieta na karton zbiorczy')

    def test_pdf_etap1_shows_renamed_label(self):
        # PDF finalny to skompresowany binarny strumień (WeasyPrint) - zwykły
        # tekst w nim nie występuje, więc renderujemy wprost szablon (patrz
        # test_pdf_etap1_shows_split_nadzor).
        from django.template.loader import render_to_string
        cb = getattr(self.prod, 'checklist_before', None)
        html = render_to_string('productions/pdf/etap1.html', {'production': self.prod, 'cb': cb})
        self.assertIn('Etykieta UMK - SAP', html)


class PackagingGateAndCorrectionTests(TestCase):
    """Checklista pakowania (Etap III): dwie nadrzędne pozycje (zgodność z
    próbką wzorcową / z protokołem analizy) muszą być "Tak", zanim reszta
    listy w ogóle się pokaże - w przeciwnym razie można skierować do korekty
    (rejestr PackagingCorrection), a po naprawieniu oznaczyć jako wykonaną
    (mail do zespołu)."""

    def setUp(self):
        self.user = _make_user('gateuser', 'PP')
        self.client.force_login(self.user)
        self.prod = FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='full')
        self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.prod.refresh_from_db()

    def _items(self):
        return self.prod.checklist_after.packaging_items.all()

    def _post(self, status_by_item, extra=None):
        items = self._items()
        data = {
            'packaging-TOTAL_FORMS': str(items.count()),
            'packaging-INITIAL_FORMS': str(items.count()),
            **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(items)},
        }
        for i, pi in enumerate(items):
            status = status_by_item.get(pi.item)
            if status:
                data[f'packaging-{i}-status'] = status
        data.update(extra or {})
        return self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', data)

    def test_hidden_id_field_rendered_for_every_item_even_when_row_hidden(self):
        # Regresja: wiersze pozycji spoza bramki są ukrywane w szablonie, ale
        # ich ukryte pole "id" formsetu MUSI być wysyłane zawsze - inaczej
        # Django uznaje cały formset za niepoprawny (deklarowana w management
        #_form liczba formularzy się nie zgadza z tym, co faktycznie przyszło),
        # więc zapis/"Skieruj do korekty" nic nie robi (strona 200, bez zmian).
        import re
        resp = self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.assertFalse(resp.context['gate_ok'])
        ids_in_html = set(re.findall(r'name="packaging-(\d+)-id"', resp.content.decode()))
        self.assertEqual(len(ids_in_html), self._items().count())

    def test_rest_of_list_hidden_until_gate_items_are_tak(self):
        resp = self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.assertFalse(resp.context['gate_ok'])
        self.assertContains(resp, 'Reszta checklisty pojawi się dopiero')
        self.assertNotContains(resp, '<th>Korekta</th>')

    def test_rest_of_list_shown_once_gate_items_are_tak(self):
        self._post({'zgodny_wzorcowa': 'tak', 'zgodny_protokol': 'tak'}, {'save': '1'})
        resp = self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.assertTrue(resp.context['gate_ok'])
        self.assertContains(resp, '<th>Korekta</th>')

    def test_complete_blocked_while_gate_items_not_tak(self):
        resp = self._post(
            {'zgodny_wzorcowa': 'tak', 'zgodny_protokol': 'nie'},
            {'complete': '1', **_formset_status_fields('packaging', self._items())},
        )
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertIsNone(self.prod.checklist_after.completed_at)

    def test_send_to_correction_creates_registry_entry(self):
        self._post({'zgodny_wzorcowa': 'nie', 'zgodny_protokol': 'tak'}, {'send_to_correction': '1'})
        self.prod.refresh_from_db()
        corrections = self.prod.checklist_after.packaging_corrections.all()
        self.assertEqual(corrections.count(), 1)
        self.assertIsNone(corrections.first().resolved_at)

    def test_send_to_correction_refused_when_gate_already_ok(self):
        self._post({'zgodny_wzorcowa': 'tak', 'zgodny_protokol': 'tak'}, {'send_to_correction': '1'})
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.checklist_after.packaging_corrections.count(), 0)

    def test_resolve_correction_sends_email_and_marks_resolved(self):
        self._post({'zgodny_wzorcowa': 'nie', 'zgodny_protokol': 'nie'}, {'send_to_correction': '1'})
        self.prod.refresh_from_db()
        correction = self.prod.checklist_after.packaging_corrections.get()
        self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', {
            'resolve_correction': str(correction.pk), 'resolution_note': 'Wymieniono etykietę.',
        })
        correction.refresh_from_db()
        self.assertIsNotNone(correction.resolved_at)
        self.assertEqual(correction.resolved_by, self.user)
        self.assertEqual(correction.resolution_note, 'Wymieniono etykietę.')
        self.assertTrue(
            EmailLog.objects.filter(production=self.prod, subject__icontains='Korekta wykonana').exists()
        )

    def test_resolve_correction_requires_resolution_note(self):
        self._post({'zgodny_wzorcowa': 'nie', 'zgodny_protokol': 'tak'}, {'send_to_correction': '1'})
        self.prod.refresh_from_db()
        correction = self.prod.checklist_after.packaging_corrections.get()
        self.client.post(f'/{self.prod.pk}/etap2/pakowanie/', {'resolve_correction': str(correction.pk)})
        correction.refresh_from_db()
        self.assertIsNone(correction.resolved_at)

    def test_registry_shows_up_on_page(self):
        self._post({'zgodny_wzorcowa': 'nie', 'zgodny_protokol': 'tak'}, {'send_to_correction': '1'})
        resp = self.client.get(f'/{self.prod.pk}/etap2/pakowanie/')
        self.assertContains(resp, 'Rejestr uwag')


class SensoryGateAndCorrectionTests(TestCase):
    """Checklista sensoryczna (Etap III): żaden z 7 parametrów (patrz
    SensoryParam.PARAM_CHOICES) nie może być "Nie", żeby zatwierdzić -
    w przeciwnym razie można skierować do korekty (jeden wspólny przycisk,
    jeden wpis w rejestrze SensoryCorrection zbierający uwagi ze wszystkich
    pozycji na "nie"), a po naprawieniu oznaczyć jako wykonaną (z opisem,
    co zostało zrobione) - mail do zespołu. "Nie dotyczy" nie blokuje."""

    def setUp(self):
        self.user = _make_user('sensgateuser', 'RD')
        self.client.force_login(self.user)
        self.prod = FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='full')
        self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.prod.refresh_from_db()

    def _params(self):
        return self.prod.checklist_after.sensory_params.all()

    def _post(self, status_by_param, extra=None):
        params = self._params()
        data = {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(params.count()),
            'sensory-INITIAL_FORMS': str(params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(params)},
        }
        for i, sp in enumerate(params):
            status = status_by_param.get(sp.param)
            if status:
                data[f'sensory-{i}-status'] = status
        data.update(extra or {})
        return self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', data)

    def _all_tak(self):
        return {key: 'tak' for key, _ in SensoryParam.PARAM_CHOICES}

    def test_next_blocked_when_any_param_is_nie(self):
        statuses = self._all_tak()
        statuses['smak'] = 'nie'
        resp = self._post(statuses, {'next': '1'})
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertIsNone(self.prod.checklist_after.sensory_completed_at)

    def test_next_allowed_when_nd_present(self):
        statuses = self._all_tak()
        statuses['wilgotnosc'] = 'nd'
        resp = self._post(statuses, {'next': '1'})
        self.assertEqual(resp.status_code, 302)
        self.prod.refresh_from_db()
        self.assertIsNotNone(self.prod.checklist_after.sensory_completed_at)

    def test_send_to_correction_creates_single_registry_entry_for_all_nie_rows(self):
        statuses = self._all_tak()
        statuses['smak'] = 'nie'
        statuses['zapach'] = 'nie'
        self._post(statuses, {'send_to_correction': '1'})
        self.prod.refresh_from_db()
        corrections = self.prod.checklist_after.sensory_corrections.all()
        self.assertEqual(corrections.count(), 1)
        note = corrections.first().note
        self.assertIn('Smak', note)
        self.assertIn('Zapach', note)
        self.assertNotIn('Kolor', note)

    def test_send_to_correction_refused_when_gate_already_ok(self):
        self._post(self._all_tak(), {'send_to_correction': '1'})
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.checklist_after.sensory_corrections.count(), 0)

    def test_resolve_correction_requires_resolution_note(self):
        statuses = self._all_tak()
        statuses['smak'] = 'nie'
        self._post(statuses, {'send_to_correction': '1'})
        self.prod.refresh_from_db()
        correction = self.prod.checklist_after.sensory_corrections.get()
        self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', {'resolve_correction': str(correction.pk)})
        correction.refresh_from_db()
        self.assertIsNone(correction.resolved_at)

    def test_resolve_correction_sends_email_and_marks_resolved(self):
        statuses = self._all_tak()
        statuses['smak'] = 'nie'
        self._post(statuses, {'send_to_correction': '1'})
        self.prod.refresh_from_db()
        correction = self.prod.checklist_after.sensory_corrections.get()
        self.client.post(f'/{self.prod.pk}/etap2/sensoryczne/', {
            'resolve_correction': str(correction.pk), 'resolution_note': 'Poprawiono recepturę.',
        })
        correction.refresh_from_db()
        self.assertIsNotNone(correction.resolved_at)
        self.assertEqual(correction.resolved_by, self.user)
        self.assertEqual(correction.resolution_note, 'Poprawiono recepturę.')
        self.assertTrue(
            EmailLog.objects.filter(production=self.prod, subject__icontains='Korekta wykonana').exists()
        )

    def test_registry_shows_up_on_page(self):
        statuses = self._all_tak()
        statuses['smak'] = 'nie'
        self._post(statuses, {'send_to_correction': '1'})
        resp = self.client.get(f'/{self.prod.pk}/etap2/sensoryczne/')
        self.assertContains(resp, 'Rejestr uwag')


class ChecklistBeforeProgressDisplayTests(TestCase):
    """Panel szczegółów produkcji pokazuje postęp checklisty przed produkcją
    jako "X/Y zatwierdzonych" (X = pozycje z jakąkolwiek odpowiedzią Tak/Nie/
    Nie dotyczy, Y = wszystkie pozycje w tym linia pakująca) zamiast
    pojedynczych wartości pól."""

    def setUp(self):
        self.sc = _make_user('progresssc', 'SC')
        self.client.force_login(self.sc)
        self.prod = FirstProduction.objects.create(sap_zlecenie='1', product_name='X', scope='full')

    def test_no_checklist_shows_nothing_filled(self):
        resp = self.client.get(f'/{self.prod.pk}/')
        self.assertContains(resp, 'Checklista nie została jeszcze wypełniona')

    def test_partial_checklist_shows_fraction(self):
        from .views import CHECKLIST_BEFORE_STATUS_FIELDS
        cb = ChecklistBefore.objects.create(production=self.prod, order_updated_status='tak')
        resp = self.client.get(f'/{self.prod.pk}/')
        total = len(CHECKLIST_BEFORE_STATUS_FIELDS) + 1
        self.assertContains(resp, f'1/{total}')

    def test_fully_filled_checklist_shows_full_fraction(self):
        from .views import CHECKLIST_BEFORE_STATUS_FIELDS
        _create_full_checklist_before(self.prod)
        resp = self.client.get(f'/{self.prod.pk}/')
        total = len(CHECKLIST_BEFORE_STATUS_FIELDS) + 1
        self.assertContains(resp, f'{total}/{total}')


class MultiplePackagingLinksTests(TestCase):
    """Jedna sensoryka może mieć wiele powiązanych pakowań (patrz
    FirstProduction.linked_packaging_set) - każde pakowanie dalej wskazuje
    dokładnie jedną sensorykę."""

    def setUp(self):
        self.sd = _make_user('multilinksd', 'SD')
        self.client.force_login(self.sd)
        self.sensory = FirstProduction.objects.create(
            sap_zlecenie='S1', product_name='Sensory', scope='sensory', acceptor=self.sd)
        self.pack1 = FirstProduction.objects.create(
            sap_zlecenie='P1', product_name='Pack1', scope='packaging', acceptor=self.sd)
        self.pack2 = FirstProduction.objects.create(
            sap_zlecenie='P2', product_name='Pack2', scope='packaging', acceptor=self.sd)
        self.client.get(f'/{self.sensory.pk}/etap2/sensoryczne/')

    def _link(self, packaging):
        return self.client.post(f'/{self.sensory.pk}/etap2/powiaz-pakowanie/',
                                 {'packaging_production': packaging.pk})

    def test_can_link_two_packaging_productions(self):
        self._link(self.pack1)
        self._link(self.pack2)
        self.sensory.refresh_from_db()
        linked = set(self.sensory.linked_packaging_set.values_list('pk', flat=True))
        self.assertEqual(linked, {self.pack1.pk, self.pack2.pk})

    def test_link_form_still_available_after_first_link(self):
        self._link(self.pack1)
        resp = self.client.get(f'/{self.sensory.pk}/etap2/sensoryczne/')
        self.assertIsNotNone(resp.context['link_form'])
        self.assertContains(resp, 'Dodaj pakownię')

    def test_sensory_page_lists_both_linked_packagings(self):
        self._link(self.pack1)
        self._link(self.pack2)
        resp = self.client.get(f'/{self.sensory.pk}/etap2/sensoryczne/')
        self.assertContains(resp, 'Pack1')
        self.assertContains(resp, 'Pack2')

    def test_production_detail_toolbar_links_to_each_packaging_not_just_first(self):
        # Zgłoszony bug: przycisk "Pakowanie (powiązane zlecenie)" na stronie
        # szczegółów produkcji sensorycznej pokazywał tylko pierwsze
        # powiązanie zamiast listy wszystkich.
        self._link(self.pack1)
        self._link(self.pack2)
        resp = self.client.get(f'/{self.sensory.pk}/')
        self.assertContains(resp, f'/{self.pack1.pk}/etap2/pakowanie/')
        self.assertContains(resp, f'/{self.pack2.pk}/etap2/pakowanie/')
        self.assertContains(resp, 'Pakowanie - Pack1')
        self.assertContains(resp, 'Pakowanie - Pack2')

    def test_production_detail_toolbar_single_link_keeps_old_label(self):
        self._link(self.pack1)
        resp = self.client.get(f'/{self.sensory.pk}/')
        self.assertContains(resp, 'Pakowanie (powiązane zlecenie)')
        self.assertNotContains(resp, 'Pakowanie - Pack1')

    def test_etap2_ready_requires_all_linked_packagings_done(self):
        from .views import _etap2_fully_done
        self._link(self.pack1)
        self._link(self.pack2)
        self.sensory.refresh_from_db()
        sensory_params = self.sensory.checklist_after.sensory_params.all()
        self.client.post(f'/{self.sensory.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            **_formset_status_fields('sensory', sensory_params),
            'next': '1',
        })
        self.sensory.refresh_from_db()
        self.assertFalse(_etap2_fully_done(self.sensory))

        for pack in (self.pack1, self.pack2):
            self.client.get(f'/{pack.pk}/etap2/pakowanie/')
            pack.refresh_from_db()
            items = pack.checklist_after.packaging_items.all()
            _mark_packaging_na(pack)
            self.client.post(f'/{pack.pk}/etap2/pakowanie/', {
                'packaging-TOTAL_FORMS': str(items.count()),
                'packaging-INITIAL_FORMS': str(items.count()),
                **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(items)},
                **_formset_status_fields('packaging', items),
                **_PACKAGING_ALL_NA,
                'complete': '1',
            })
            self.sensory.refresh_from_db()
            if pack.pk == self.pack1.pk:
                self.assertFalse(_etap2_fully_done(self.sensory))

        self.sensory.refresh_from_db()
        self.assertTrue(_etap2_fully_done(self.sensory))

    def test_release_from_sensory_does_not_release_any_linked_packaging(self):
        self._link(self.pack1)
        self._link(self.pack2)
        self.sensory.refresh_from_db()
        sensory_params = self.sensory.checklist_after.sensory_params.all()
        self.client.post(f'/{self.sensory.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            **_formset_status_fields('sensory', sensory_params),
            'next': '1',
        })
        for pack in (self.pack1, self.pack2):
            self.client.get(f'/{pack.pk}/etap2/pakowanie/')
            pack.refresh_from_db()
            items = pack.checklist_after.packaging_items.all()
            _mark_packaging_na(pack)
            self.client.post(f'/{pack.pk}/etap2/pakowanie/', {
                'packaging-TOTAL_FORMS': str(items.count()),
                'packaging-INITIAL_FORMS': str(items.count()),
                **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(items)},
                **_formset_status_fields('packaging', items),
                **_PACKAGING_ALL_NA,
                'complete': '1',
            })
        self.client.post(f'/{self.sensory.pk}/etap3/', {
            'decision': 'accept',
            'acceptance_signature': '',
        })
        self.sensory.refresh_from_db()
        self.pack1.refresh_from_db()
        self.pack2.refresh_from_db()
        self.assertEqual(self.sensory.status, 'zwolniona')
        self.assertEqual(self.pack1.status, 'etap2')
        self.assertEqual(self.pack2.status, 'etap2')

    def test_correction_picker_required_when_multiple_links(self):
        self._link(self.pack1)
        self._link(self.pack2)
        self.sensory.refresh_from_db()
        sensory_params = self.sensory.checklist_after.sensory_params.all()
        self.client.post(f'/{self.sensory.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            **_formset_status_fields('sensory', sensory_params),
            'next': '1',
        })
        for pack in (self.pack1, self.pack2):
            self.client.get(f'/{pack.pk}/etap2/pakowanie/')
            pack.refresh_from_db()
            items = pack.checklist_after.packaging_items.all()
            _mark_packaging_na(pack)
            self.client.post(f'/{pack.pk}/etap2/pakowanie/', {
                'packaging-TOTAL_FORMS': str(items.count()),
                'packaging-INITIAL_FORMS': str(items.count()),
                **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(items)},
                **_formset_status_fields('packaging', items),
                **_PACKAGING_ALL_NA,
                'complete': '1',
            })
        resp = self.client.post(f'/{self.sensory.pk}/etap3/', {
            'decision': 'correction',
            'correction_comment': 'Zle opakowanie',
            'correction_return_stage': 'packaging',
            'acceptance_signature': '',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context['form'].errors.get('correction_packaging_target'))

    def test_correction_picker_resets_only_chosen_packaging(self):
        self._link(self.pack1)
        self._link(self.pack2)
        self.sensory.refresh_from_db()
        sensory_params = self.sensory.checklist_after.sensory_params.all()
        self.client.post(f'/{self.sensory.pk}/etap2/sensoryczne/', {
            'production_date': '2026-08-10',
            'sensory-TOTAL_FORMS': str(sensory_params.count()),
            'sensory-INITIAL_FORMS': str(sensory_params.count()),
            **{f'sensory-{i}-id': str(sp.pk) for i, sp in enumerate(sensory_params)},
            **_formset_status_fields('sensory', sensory_params),
            'next': '1',
        })
        for pack in (self.pack1, self.pack2):
            self.client.get(f'/{pack.pk}/etap2/pakowanie/')
            pack.refresh_from_db()
            items = pack.checklist_after.packaging_items.all()
            _mark_packaging_na(pack)
            self.client.post(f'/{pack.pk}/etap2/pakowanie/', {
                'packaging-TOTAL_FORMS': str(items.count()),
                'packaging-INITIAL_FORMS': str(items.count()),
                **{f'packaging-{i}-id': str(pi.pk) for i, pi in enumerate(items)},
                **_formset_status_fields('packaging', items),
                **_PACKAGING_ALL_NA,
                'complete': '1',
            })
        resp = self.client.post(f'/{self.sensory.pk}/etap3/', {
            'decision': 'correction',
            'correction_comment': 'Zle opakowanie',
            'correction_return_stage': 'packaging',
            'correction_packaging_target': str(self.pack1.pk),
            'acceptance_signature': '',
        })
        self.assertEqual(resp.status_code, 302)
        self.pack1.refresh_from_db()
        self.pack2.refresh_from_db()
        self.assertIsNone(self.pack1.checklist_after.completed_at)
        self.assertIsNotNone(self.pack2.checklist_after.completed_at)


class ScopeHidesTypAndLayoutFieldsTests(TestCase):
    """Typ A/B i Layout dotyczą linii produkcyjnej/pakowania - dla "tylko
    sensoryka" nie ma ich czym uzupełnić, więc formularz je ukrywa (JS,
    oparte na polu Zakres produkcji) - pola zostają opcjonalne (blank=True),
    więc ukrycie nie blokuje zapisu."""

    def setUp(self):
        self.sd = _make_user('scopehidesd', 'SD')
        self.client.force_login(self.sd)

    def test_edit_form_has_wrappers_and_hide_logic_for_scope_sensory(self):
        resp = self.client.get('/nowa/')
        self.assertContains(resp, 'id="typ-produkcji-wrap"')
        self.assertContains(resp, 'id="layout-wrap"')
        self.assertContains(resp, "scopeSelect.value === 'sensory'")

    def test_sensory_production_saves_without_typ_or_layout(self):
        resp = self.client.post('/nowa/', {
            'sap_zlecenie': '1', 'product_name': 'X', 'scope': 'sensory', 'zmiany': '2 zmiany',
        })
        self.assertEqual(resp.status_code, 302, resp.context['form'].errors if resp.status_code == 200 else None)
        prod = FirstProduction.objects.get(sap_zlecenie='1')
        self.assertEqual(prod.typ_produkcji, '')
        self.assertEqual(prod.layout, '')
