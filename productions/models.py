from django.core.validators import RegexValidator
from django.db import models
from django.contrib.auth.models import User
from django.db.models.signals import post_save
from django.dispatch import receiver

ITEM_STATUS = [('tak', 'Tak'), ('nie', 'Nie'), ('nd', 'Nie dotyczy'), ('', '-')]

chip_number_validator = RegexValidator(r'^\d{5}$', 'Numer chip musi składać się z dokładnie 5 cyfr.')

DEPT_CHOICES = [
    ('RD',  'R&D'),
    ('SC',  'SC'),
    ('QL',  'QL'),
    ('QA',  'QA'),
    ('SD',  'SD'),
    ('PP',  'PP'),
    ('CE',  'CE'),
    ('TE',  'PT'),
    ('SL',  'Sprzedaż Lubeck'),
    # IT - tylko do oznaczenia konta w panelu użytkowników (np. admini
    # techniczni bez udziału w produkcji). Celowo nieużywane w zespole
    # produkcji/akceptującym (FirstProductionForm ma własną, jawną listę
    # działów) i w checklistach - nie nadzoruje żadnego wiersza.
    ('IT',  'IT'),
]


# ──────────────────────────────────────────────────────────
# Profil użytkownika (dział)
# ──────────────────────────────────────────────────────────

class UserProfile(models.Model):
    user        = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    department  = models.CharField('Dział', max_length=10, choices=DEPT_CHOICES, blank=True)
    chip_number = models.CharField(
        'Numer chip', max_length=5, unique=True, null=True, blank=True,
        validators=[chip_number_validator],
        help_text='5-cyfrowy numer identyfikacyjny (karta chip) - nie służy już do logowania.',
    )
    # Pula odbiorców zbiorczych powiadomień (patrz _notification_pool_emails
    # w views.py) obejmuje nie tylko stałą listę adresów z Zarządzania, ale
    # też konta z aplikacji - to pole pozwala wykluczyć konkretną osobę z tej
    # puli (np. konto techniczne/testowe), bez usuwania jej konta.
    notify_in_pool = models.BooleanField('Uwzględniaj w zbiorczych powiadomieniach email', default=True)

    class Meta:
        verbose_name = 'Profil użytkownika'
        verbose_name_plural = 'Profile użytkowników'
        ordering = ['department', 'user__last_name']

    def __str__(self):
        name = self.user.get_full_name() or self.user.username
        dept = self.get_department_display()
        return f"{name} ({dept})" if dept else name


@receiver(post_save, sender=User)
def _ensure_profile(sender, instance, created, **kwargs):
    if created:
        UserProfile.objects.get_or_create(user=instance)


# ──────────────────────────────────────────────────────────
# Helper: FK do użytkownika z danego działu
# ──────────────────────────────────────────────────────────

def _person_fk(dept_code, related, label):
    return models.ForeignKey(
        User,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name=related,
        verbose_name=label,
    )


# ──────────────────────────────────────────────────────────
# Pierwsza Produkcja
# ──────────────────────────────────────────────────────────

class FirstProduction(models.Model):
    STATUS_CHOICES = [
        ('nowa',      'Nowa'),
        ('etap1',     'Etap I'),
        ('etap2',     'Etap II – Produkcja'),
        ('etap3',     'Etap III – Test pakowania'),
        ('zwolniona', 'Zwolniona do sprzedaży'),
    ]
    TYP_CHOICES = [('A', 'A'), ('B', 'B'), ('', '–')]

    SCOPE_CHOICES = [
        ('full',      'Produkcja z sensoryką i pakowaniem'),
        ('sensory',   'Tylko produkcja (sensoryka)'),
        ('packaging', 'Tylko pakowanie'),
    ]

    # ── Dane z SAP (ekstrakcja AI ze zrzutu) ─────────────
    sap_zlecenie = models.CharField('Zlecenie SAP', max_length=20, blank=True)
    sap_material = models.CharField('Nr materiału SAP', max_length=20, blank=True)
    product_name = models.CharField('Krótki tekst materiału', max_length=300)

    # ── Szczegółowe informacje ────────────────────────────
    scope          = models.CharField('Zakres produkcji', max_length=10,
                                      choices=SCOPE_CHOICES, default='full')
    data_produkcji = models.DateField('Data produkcji', null=True, blank=True)
    zmiany         = models.CharField('Zmiany', max_length=300, blank=True)
    layout         = models.CharField('Layout', max_length=20, blank=True)
    typ_produkcji  = models.CharField('Typ produkcji A/B', max_length=1,
                                      choices=TYP_CHOICES, blank=True)
    komentarz      = models.TextField('Komentarz', blank=True)
    fert_number    = models.CharField('Numer FERT', max_length=50, blank=True)

    # ── Numery ─────────────────────────────────────────────
    packaging_line = models.CharField('Linia pakująca', max_length=50, blank=True)
    rd_number      = models.CharField('Nr receptury R&D', max_length=50, blank=True)
    recipe         = models.CharField('Receptura powiązana', max_length=100, blank=True)
    crm_project_nr = models.CharField('CRM Projekt Nr.', max_length=50, blank=True)

    # ── Powiązanie sensoryka ↔ pakowanie (produkcje z rozdzielonym zakresem) ──
    # Kierunek jest teraz asymetryczny: jedna produkcja "tylko pakowanie" ma
    # zawsze dokładnie jedną powiązaną sensorykę (to pole, ustawiane po jej
    # stronie), ale jedna sensoryka może mieć wiele powiązanych pakowań (patrz
    # related_name linked_packaging_set) - jedno zlecenie sensoryczne bywa
    # pakowane na kilka różnych sposobów/linii. Sensoryka sama NIE ustawia już
    # tego pola u siebie (patrz link_packaging_production w views.py).
    linked_production = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL, related_name='linked_packaging_set',
        verbose_name='Powiązana produkcja',
    )
    linked_at = models.DateTimeField('Data powiązania', null=True, blank=True)
    linked_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
        verbose_name='Powiązano przez',
    )

    # ── Zespół (FK → User) ────────────────────────────────
    person_rd  = _person_fk('RD',  'prod_rd',  'R&D')
    person_sc  = _person_fk('SC',  'prod_sc',  'SC')
    person_ql  = _person_fk('QL',  'prod_ql',  'QL')
    person_qa  = _person_fk('QA',  'prod_qa',  'QA')
    person_sd  = _person_fk('SD',  'prod_sd',  'SD')
    person_pp  = _person_fk('PP',  'prod_pp',  'PP')
    person_ce  = _person_fk('CE',  'prod_ce',  'CE')
    person_te  = _person_fk('TE',  'prod_te',  'PT')
    person_sl  = _person_fk('SL',  'prod_sl',  'Sprzedaż Lubeck')

    # Jawne oznaczenie "nie dotyczy" dla podpisu pakowania (Etap III) - osobne
    # od samego person_* (pusty person_* bez tej flagi oznacza stan
    # nierozstrzygnięty "---", a nie "nie dotyczy"), patrz
    # _PACKAGING_TEAM_NA_FIELDS i _packaging_signatures_resolved w views.py.
    pkg_na_sd = models.BooleanField('Pakowanie: SD nie dotyczy', default=False)
    pkg_na_pp = models.BooleanField('Pakowanie: PP nie dotyczy', default=False)
    pkg_na_qa = models.BooleanField('Pakowanie: QA nie dotyczy', default=False)
    pkg_na_ql = models.BooleanField('Pakowanie: QL nie dotyczy', default=False)
    pkg_na_ce = models.BooleanField('Pakowanie: CE nie dotyczy', default=False)

    # ── Akceptacja / email ────────────────────────────────
    acceptor       = _person_fk('SD', 'prod_acceptor', 'Osoba akceptująca (SD)')
    acceptor_email = models.EmailField('Email akceptującego', blank=True)

    # ── Status i metadane ─────────────────────────────────
    status         = models.CharField('Status', max_length=20,
                                      choices=STATUS_CHOICES, default='nowa')
    sap_screenshot = models.ImageField('Screenshot SAP',
                                       upload_to='sap_screenshots/', blank=True, null=True)
    email_sent     = models.BooleanField('Mail wysłany', default=False)
    email_sent_at  = models.DateTimeField('Data wysłania maila', null=True, blank=True)
    reminder_sent_at = models.DateTimeField('Data wysłania przypomnienia', null=True, blank=True)
    reminder_24h_sent_at = models.DateTimeField('Data wysłania przypomnienia 24h przed', null=True, blank=True)
    # Jednorazowe potwierdzenie daty produkcji przez dział Planowania (SC) -
    # dopóki jest puste, data_produkcji może być edytowana (patrz
    # PRODUCTION_FIELD_DEPT_LOCKS w forms.py); po ustawieniu pole jest
    # zablokowane dla wszystkich poza adminem (patrz confirm_production_date
    # w views.py).
    data_confirmed_at = models.DateTimeField('Data produkcji potwierdzona przez Planowanie (SC)', null=True, blank=True)
    created_at     = models.DateTimeField(auto_now_add=True)
    updated_at     = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-data_produkcji', '-created_at']
        verbose_name = 'Pierwsza Produkcja'
        verbose_name_plural = 'Pierwsze Produkcje'

    def __str__(self):
        return f"{self.sap_zlecenie or self.sap_material or '—'} | {self.product_name}"

    def get_status_badge(self):
        colors = {
            'nowa': 'secondary', 'etap1': 'info', 'etap2': 'warning',
            'etap3': 'primary', 'zwolniona': 'success',
        }
        return colors.get(self.status, 'secondary')

    @property
    def is_sensory_only(self):
        return self.scope == 'sensory'

    @property
    def is_packaging_only(self):
        return self.scope == 'packaging'

    @property
    def skips_sensory(self):
        return self.scope == 'packaging'


# ──────────────────────────────────────────────────────────
# Checklista PRZED
# ──────────────────────────────────────────────────────────

class ChecklistBefore(models.Model):
    production = models.OneToOneField(
        FirstProduction, on_delete=models.CASCADE, related_name='checklist_before'
    )
    order_updated_status  = models.CharField(max_length=3, choices=ITEM_STATUS, blank=True)
    order_updated_uwagi   = models.TextField(blank=True)
    pwpr_status           = models.CharField(max_length=3, choices=ITEM_STATUS, blank=True)
    pwpr_uwagi            = models.TextField(blank=True)
    pwpr_manual_status    = models.CharField(
        'Uwaga ustaw PWPR ręcznie (w przypadku odroczenia produkcji)',
        max_length=3, choices=ITEM_STATUS, blank=True,
    )
    pwpr_manual_uwagi     = models.TextField(blank=True)
    analysis_form_status  = models.CharField(max_length=3, choices=ITEM_STATUS, blank=True)
    analysis_form_version = models.CharField('Wersja dokumentu', max_length=50, blank=True)
    zero_sample_status    = models.CharField(max_length=3, choices=ITEM_STATUS, blank=True)
    zero_sample_uwagi     = models.TextField(blank=True)
    production_card_status  = models.CharField(max_length=3, choices=ITEM_STATUS, blank=True)
    production_card_uwagi   = models.TextField(blank=True)
    # Pytanie "Czy maszyna produkcyjna/pakująca jest przystosowana..."
    # rozbite na dwa osobne pytania wg nadzoru - produkcyjna (PT/R&D) i
    # pakująca (CE/PP) mogą mieć różną gotowość technologiczną.
    machine_suitable_production_status = models.CharField(max_length=3, choices=ITEM_STATUS, blank=True)
    machine_suitable_production_uwagi  = models.TextField(blank=True)
    machine_suitable_packaging_status  = models.CharField(max_length=3, choices=ITEM_STATUS, blank=True)
    machine_suitable_packaging_uwagi   = models.TextField(blank=True)
    packaging_layout_status = models.CharField(max_length=3, choices=ITEM_STATUS, blank=True)
    packaging_layout_uwagi  = models.TextField(blank=True)
    collective_label_status = models.CharField(max_length=3, choices=ITEM_STATUS, blank=True)
    collective_label_uwagi  = models.TextField(blank=True)
    date_format_status    = models.CharField(max_length=3, choices=ITEM_STATUS, blank=True)
    date_format_uwagi     = models.TextField(blank=True)
    bom_set_status        = models.CharField(max_length=3, choices=ITEM_STATUS, blank=True)
    bom_set_uwagi         = models.TextField(blank=True)
    ean_etykieta_status   = models.CharField('EAN - etykieta', max_length=3, choices=ITEM_STATUS, blank=True)
    ean_etykieta_uwagi    = models.TextField(blank=True)
    ean_karton_status     = models.CharField('EAN - karton', max_length=3, choices=ITEM_STATUS, blank=True)
    ean_karton_uwagi      = models.TextField(blank=True)
    etykieta_umk_status   = models.CharField('Etykieta UMK', max_length=3, choices=ITEM_STATUS, blank=True)
    etykieta_umk_uwagi    = models.TextField(blank=True)
    planned_yield_kg      = models.CharField('Planowana wydajność kg/h', max_length=50, blank=True)
    planned_yield_takty   = models.CharField('Takty', max_length=50, blank=True)
    additional_samples_status = models.CharField(max_length=3, choices=ITEM_STATUS, blank=True)
    additional_samples_count  = models.CharField('Ilość próbek', max_length=20, blank=True)
    additional_samples_uwagi  = models.TextField('Uwagi (dodatkowe próbki/UMK)', blank=True)
    # Potwierdzenia - imię i nazwisko osoby z danego działu, która ostatnio
    # zapisała checklistę (patrz _stamp_checklist_before_confirmation w
    # views.py) - nie jest to już ręcznie wpisywane pole tekstowe.
    confirm_rd  = models.CharField('Potwierdził R&D', max_length=100, blank=True)
    confirm_sd  = models.CharField('Potwierdził SD',  max_length=100, blank=True)
    confirm_sc  = models.CharField('Potwierdził SC',  max_length=100, blank=True)
    confirm_qa  = models.CharField('Potwierdził QA',  max_length=100, blank=True)
    confirm_ql  = models.CharField('Potwierdził QL',  max_length=100, blank=True)
    confirm_te  = models.CharField('Potwierdził PT',  max_length=100, blank=True)
    confirm_pp  = models.CharField('Potwierdził PP',  max_length=100, blank=True)
    confirm_ce  = models.CharField('Potwierdził CE',  max_length=100, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at   = models.DateTimeField(auto_now_add=True)
    updated_at   = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Checklista Przed'

    def __str__(self):
        return f"Checklista przed – {self.production}"

    def is_complete(self):
        return bool(self.confirm_sd and self.confirm_qa)


# ──────────────────────────────────────────────────────────
# Checklista PO
# ──────────────────────────────────────────────────────────

class ChecklistAfter(models.Model):
    production      = models.OneToOneField(
        FirstProduction, on_delete=models.CASCADE, related_name='checklist_after'
    )
    production_line = models.CharField('Linia prod.', max_length=50, blank=True)
    packaging_line  = models.CharField('Linia pakuj.', max_length=50, blank=True)
    production_date = models.DateField('Data produkcji', null=True, blank=True)
    person_rd  = models.CharField('R&D',  max_length=100, blank=True)
    person_sc  = models.CharField('SC',   max_length=100, blank=True)
    person_ql  = models.CharField('QL',   max_length=100, blank=True)
    person_qa  = models.CharField('QA',   max_length=100, blank=True)
    person_sd  = models.CharField('SD',   max_length=100, blank=True)
    person_pp  = models.CharField('PP',   max_length=100, blank=True)
    person_ce  = models.CharField('CE',   max_length=100, blank=True)
    person_te  = models.CharField('PT', max_length=100, blank=True)
    person_sl  = models.CharField('Sprzedaż Lubeck', max_length=100, blank=True)
    sample_start  = models.BooleanField('Próbka – Początek', default=False)
    sample_middle = models.BooleanField('Próbka – Środek',   default=False)
    sample_end    = models.BooleanField('Próbka – Koniec',   default=False)
    comparison_benchmark = models.BooleanField('Benchmark',         default=False)
    comparison_lab       = models.BooleanField('Próbka laboratoryjna', default=False)
    comparison_reference = models.BooleanField('Próbka z testów produkcyjnych', default=False)
    yield_kg    = models.CharField('Uzyskana wydajność kg/h', max_length=50, blank=True)
    yield_takty = models.CharField('Takty', max_length=50, blank=True)
    lab_samples_delivered = models.CharField(
        'Czy dostarczono próbki do laboratorium?', max_length=3,
        choices=[('tak', 'Tak'), ('nie', 'Nie'), ('nd', 'Nie dotyczy')], blank=True, default='nie',
    )
    uwagi       = models.TextField('Uwagi', blank=True)

    DECISION_CHOICES = [
        ('accept',      'Akceptacja'),
        ('conditional', 'Akceptacja warunkowa'),
        ('correction',  'Do korekty'),
    ]
    RETURN_STAGE_CHOICES = [
        ('sensory',   'Sensoryka'),
        ('packaging', 'Pakownia'),
    ]
    decision             = models.CharField('Decyzja', max_length=15,
                                             choices=DECISION_CHOICES, blank=True)
    conditional_comment  = models.TextField('Komentarz (akceptacja warunkowa)', blank=True)
    correction_comment   = models.TextField('Komentarz (do korekty)', blank=True)
    correction_return_stage = models.CharField('Powrót do etapu', max_length=10,
                                               choices=RETURN_STAGE_CHOICES, blank=True)

    final_acceptance   = models.BooleanField('Akceptacja SD', null=True)
    acceptance_date    = models.DateField('Data akceptacji', null=True, blank=True)
    acceptance_signature = models.TextField('Podpis SD', blank=True)
    # Odręczny podpis (canvas, base64 PNG) dla całego zespołu poza Sprzedażą
    # Lubeck - ta jedna dokumentuje obecność zdjęciem (photo_sl niżej), bo
    # pracuje zdalnie/nie jest fizycznie przy checkliście do podpisania.
    sig_rd  = models.TextField('Podpis R&D',  blank=True)
    sig_sc  = models.TextField('Podpis SC',   blank=True)
    sig_ql  = models.TextField('Podpis QL',   blank=True)
    sig_qa  = models.TextField('Podpis QA',   blank=True)
    sig_sd  = models.TextField('Podpis SD',   blank=True)
    sig_pp  = models.TextField('Podpis PP',   blank=True)
    sig_ce  = models.TextField('Podpis CE',   blank=True)
    sig_te  = models.TextField('Podpis PT',   blank=True)
    photo_sl = models.ImageField('Zdjęcie Sprzedaż Lubeck', upload_to='team_photos/', blank=True, null=True)
    photo_1 = models.ImageField(upload_to='production_photos/', blank=True, null=True)
    photo_2 = models.ImageField(upload_to='production_photos/', blank=True, null=True)
    photo_3 = models.ImageField(upload_to='production_photos/', blank=True, null=True)
    photo_4 = models.ImageField(upload_to='production_photos/', blank=True, null=True)
    umk_count    = models.CharField('Liczba UMK do śluzy', max_length=50, blank=True)
    umk_uwagi    = models.TextField('Uwagi (UMK)', blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    # Sensoryka ma być uzupełniana raz i tylko raz mail o akceptacji ma być
    # wysłany - ustawiane przy zatwierdzeniu ("next"), blokuje dalszą edycję
    # checklisty sensorycznej. Zerowane tylko przy korekcie kierującej z
    # powrotem do etapu sensorycznego (patrz release_production w views.py),
    # co odblokowuje dokładnie jedno kolejne uzupełnienie.
    sensory_completed_at = models.DateTimeField(null=True, blank=True)
    created_at   = models.DateTimeField(auto_now_add=True)
    updated_at   = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Checklista Po'

    def __str__(self):
        return f"Checklista po – {self.production}"

    # Pola ze zdjęciem na tym modelu - przy każdym zapisie, w którym pole
    # faktycznie się zmieniło, zdjęcie trafia też do galerii aplikacji (patrz
    # _archive_production_photo niżej) - "rodzaj" używany tam do opisu wpisu.
    _PHOTO_FIELDS = {
        'photo_sl': 'sl', 'photo_1': 'extra', 'photo_2': 'extra',
        'photo_3': 'extra', 'photo_4': 'extra',
    }

    def save(self, *args, **kwargs):
        is_new = self.pk is None
        old_values = {}
        if not is_new:
            old_values = type(self).objects.filter(pk=self.pk).values(*self._PHOTO_FIELDS).first() or {}
        super().save(*args, **kwargs)
        if is_new:
            self._create_default_params()
        for field, kind in self._PHOTO_FIELDS.items():
            value = getattr(self, field)
            if value and value.name != old_values.get(field):
                _archive_production_photo(self.production, kind, value)

    def _create_default_params(self):
        for key, _ in SensoryParam.PARAM_CHOICES:
            SensoryParam.objects.create(checklist=self, param=key)
        for key, _ in PackagingItem.ITEM_CHOICES:
            PackagingItem.objects.create(checklist=self, item=key)


class SensoryParam(models.Model):
    PARAM_CHOICES = [
        ('smak',       'Smak'),
        ('zapach',     'Zapach'),
        ('wyglad',     'Wygląd'),
        ('kolor',      'Kolor'),
        ('tekstura',   'Tekstura'),
        ('gestosc',    'Gęstość usypowa'),
        ('wilgotnosc', 'Wilgotność'),
    ]
    checklist = models.ForeignKey(ChecklistAfter, on_delete=models.CASCADE, related_name='sensory_params')
    param  = models.CharField(max_length=20, choices=PARAM_CHOICES)
    status = models.CharField(max_length=3, choices=ITEM_STATUS, blank=True)
    uwagi  = models.TextField(blank=True)
    korekta = models.TextField(blank=True)
    kto    = models.CharField(max_length=100, blank=True)
    kiedy  = models.CharField(max_length=100, blank=True)

    class Meta:
        ordering = ['id']


class PackagingItem(models.Model):
    # Logo/Skład receptury/Wypełnienie usunięte z checklisty (oznaczone "Do
    # usunięcia" w zaktualizowanym formularzu CD-00002055) - patrz migracja
    # danych, która kasuje istniejące wiersze tych pozycji. EAN rozbite na 3
    # osobne pozycje (folia/etykieta/karton), podobnie jak w checkliście
    # przed produkcją (patrz ChecklistBefore.ean_*).
    ITEM_CHOICES = [
        ('zgodny_wzorcowa', 'Czy pakowany produkt jest zgodny z próbką wzorcową'),
        ('zgodny_protokol', 'Czy produkt jest zgodny z protokołem analizy'),
        ('etykieta_umk',    'Etykieta UMK'),
        ('sap_folia',       'Nr SAP - folia'),
        ('sap_kartonik',    'Nr SAP - kartonik'),
        ('sap_kubeczek',    'Nr SAP - kubeczek'),
        ('sap_wieko',       'Nr SAP - wieko'),
        ('sap_platynka',    'Nr SAP - platynka'),
        ('sap_etykieta',    'Nr SAP - etykieta'),
        ('sap_toper',       'Nr SAP - toper'),
        ('ean_folia',       'EAN - folia'),
        ('ean_etykieta',    'EAN - etykieta'),
        ('ean_karton',      'EAN - karton'),
        ('zdjecie_produkt', 'Zdjęcie + Produkt'),
        ('zamkniecie',      'Zamknięcie opakowania (szczelność/zgrzewy)'),
        ('mhd_pd',          'Data minimalnej trwałości (BBD)'),
    ]
    checklist = models.ForeignKey(ChecklistAfter, on_delete=models.CASCADE, related_name='packaging_items')
    item   = models.CharField(max_length=30, choices=ITEM_CHOICES)
    status = models.CharField(max_length=3, choices=ITEM_STATUS, blank=True)
    uwagi  = models.TextField(blank=True)
    korekta = models.TextField(blank=True)
    kto    = models.CharField(max_length=100, blank=True)
    kiedy  = models.CharField(max_length=100, blank=True)
    # Tylko dla pozycji "Zdjęcie + Produkt" - pozostałe wiersze go nie używają.
    photo  = models.ImageField(upload_to='packaging_item_photos/', blank=True, null=True)

    class Meta:
        ordering = ['id']

    def save(self, *args, **kwargs):
        old_name = None
        if self.pk:
            old_name = type(self).objects.filter(pk=self.pk).values_list('photo', flat=True).first()
        super().save(*args, **kwargs)
        if self.photo and self.photo.name != old_name:
            _archive_production_photo(self.checklist.production, 'product', self.photo)


class CorrectionLogBase(models.Model):
    """Wspólna baza rejestru korekt (pakowanie/sensoryka) - patrz
    PackagingCorrection/SensoryCorrection. Każde skierowanie do korekty to
    nowy wpis; "Korekta wykonana" (z opisem, co faktycznie zostało zrobione)
    wysyła mail do zespołu i zamyka wpis. Jeśli problem wróci, proces się
    powtarza (nowy wpis) - stąd rejestr, nie pojedynczy stan."""
    note = models.TextField('Uwagi', blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    resolution_note = models.TextField('Co zostało zrobione', blank=True)

    class Meta:
        abstract = True
        ordering = ['-created_at']


class PackagingCorrection(CorrectionLogBase):
    """Rejestr korekt checklisty pakowania (Etap III) - dwie nadrzędne
    pozycje (zgodność z próbką wzorcową / protokołem analizy, patrz
    PackagingItem.ITEM_CHOICES) muszą być "tak", zanim reszta checklisty w
    ogóle się pokaże (patrz _packaging_gate_ok w views.py)."""
    checklist = models.ForeignKey(
        ChecklistAfter, on_delete=models.CASCADE, related_name='packaging_corrections',
    )


class SensoryCorrection(CorrectionLogBase):
    """Rejestr korekt checklisty sensorycznej (Etap III) - jeśli którykolwiek
    z 7 parametrów (patrz SensoryParam.PARAM_CHOICES) jest "nie", zatwierdzenie
    jest zablokowane, dopóki korekta nie zostanie oznaczona jako wykonana
    (patrz _sensory_gate_ok w views.py). W przeciwieństwie do pakowania (gdzie
    bramką są 2 konkretne pozycje), tu bramką jest KAŻDY wiersz - jeden wspólny
    przycisk "Skieruj do korekty" zbiera uwagi ze wszystkich pozycji na "nie"
    naraz w jeden wpis, tak samo jak w pakowaniu."""
    checklist = models.ForeignKey(
        ChecklistAfter, on_delete=models.CASCADE, related_name='sensory_corrections',
    )


# ──────────────────────────────────────────────────────────
# Etap V – Zwolnienie do sprzedaży (opcjonalny, po Etapie IV)
# ──────────────────────────────────────────────────────────

class PostReleaseChecklist(models.Model):
    """Niezależny, opcjonalny krok po Etapie IV (Zwolnienie do produkcji) -
    wypełniany przez Sprzedaż (SD). Nie blokuje ani nie jest blokowany przez
    żaden inny etap."""
    production = models.OneToOneField(
        FirstProduction, on_delete=models.CASCADE, related_name='post_release_checklist'
    )
    sluza_status = models.CharField(
        'Czy kartony są dostarczone do śluzy?', max_length=3, choices=ITEM_STATUS, blank=True,
    )
    final_acceptance_status = models.CharField(
        'Finalna akceptacja?', max_length=3,
        choices=[('tak', 'Tak'), ('nie', 'Nie')], blank=True,
    )
    completed_at     = models.DateTimeField(null=True, blank=True)
    completed_by     = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


# ──────────────────────────────────────────────────────────
# Galeria zdjęć - niezależna od cyklu życia produkcji/checklisty
# ──────────────────────────────────────────────────────────

class ProductionPhoto(models.Model):
    """Galeria wszystkich zdjęć zapisanych w aplikacji - wpis powstaje
    automatycznie w chwili zapisu zdjęcia (patrz _archive_production_photo
    niżej), wskazuje TEN SAM plik co oryginalne pole (bez kopii). Usunięcie
    produkcji nie kasuje wpisu ani pliku - zdjęcie znika z galerii dopiero po
    jawnym usunięciu (patrz gallery_photo_delete w views.py)."""
    KIND_CHOICES = [
        ('sl',     'Sprzedaż Lubeck'),
        ('extra',  'Zdjęcie dodatkowe'),
        ('product','Zdjęcie produktu/opakowania'),
    ]
    image = models.ImageField(max_length=255, upload_to='gallery/')
    production = models.ForeignKey(
        FirstProduction, on_delete=models.SET_NULL, null=True, blank=True, related_name='gallery_photos',
    )
    sap_zlecenie = models.CharField(max_length=20, blank=True)
    product_name = models.CharField(max_length=300, blank=True)
    production_date = models.DateField(null=True, blank=True)
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-uploaded_at']
        verbose_name = 'Zdjęcie w galerii'
        verbose_name_plural = 'Galeria zdjęć'

    def __str__(self):
        return f"{self.sap_zlecenie or 'bez produkcji'} - {self.image.name}"


def _archive_production_photo(production, kind, image_field):
    """Zapisuje wpis w galerii wskazujący na TEN SAM plik co image_field (bez
    kopiowania) - wołane z ChecklistAfter.save()/PackagingItem.save() przy
    każdym zapisie, w którym dane pole zdjęcia faktycznie się zmieniło."""
    if not image_field:
        return
    ProductionPhoto.objects.create(
        image=image_field.name, production=production, kind=kind,
        sap_zlecenie=production.sap_zlecenie if production else '',
        product_name=production.product_name if production else '',
        production_date=production.data_produkcji if production else None,
    )


class EmailLog(models.Model):
    production = models.ForeignKey(FirstProduction, on_delete=models.CASCADE, related_name='email_logs',
                                   null=True, blank=True)
    # TextField, nie CharField - lista adresatów (join po przecinku) rośnie z
    # liczbą przypisanych ról zespołu + stałej puli adresów, i przy w pełni
    # obsadzonym zespole łatwo przekracza 200 znaków (StringDataRightTruncation
    # na Postgresie, ale nie na SQLite - stąd błąd wychodził dopiero na Azure).
    recipient  = models.TextField()
    subject    = models.CharField(max_length=300)
    body       = models.TextField()
    sent_at    = models.DateTimeField(auto_now_add=True)
    success    = models.BooleanField(default=True)
    error_msg  = models.TextField(blank=True)
    # Wysyłka wyłączona w Ustawieniach (tryb testowy) - mail nie został
    # faktycznie wysłany, tylko zalogowany do wglądu. Osobne od success, żeby
    # nie wyglądało to w historii jak błąd wysyłki.
    skipped    = models.BooleanField('Pominięty (tryb testowy)', default=False)

    class Meta:
        ordering = ['-sent_at']

    def __str__(self):
        return f"Mail do {self.recipient} – {self.sent_at:%Y-%m-%d %H:%M}"


# ──────────────────────────────────────────────────────────
# Ustawienia aplikacji (singleton)
# ──────────────────────────────────────────────────────────

class EmailSettings(models.Model):
    """Jeden wiersz (pk=1) - globalny przełącznik wysyłki maili do grupy
    mailowej/zespołu, żeby dało się bezpiecznie testować aplikację bez
    zalewania prawdziwych adresów mailami."""
    bulk_emails_enabled = models.BooleanField(
        'Wysyłka maili do grupy mailowej włączona', default=True,
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Ustawienia email'
        verbose_name_plural = 'Ustawienia email'

    def __str__(self):
        return 'Ustawienia email'

    @classmethod
    def get_solo(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


# ──────────────────────────────────────────────────────────
# Stała pula odbiorców maili o pierwszej produkcji
# ──────────────────────────────────────────────────────────

class NotificationRecipient(models.Model):
    email      = models.EmailField('Adres email', unique=True)
    label      = models.CharField('Opis', max_length=100, blank=True)
    active     = models.BooleanField('Aktywny', default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['email']
        verbose_name = 'Stały odbiorca (pierwsza produkcja)'
        verbose_name_plural = 'Stali odbiorcy (pierwsza produkcja)'

    def __str__(self):
        return f"{self.email} ({self.label})" if self.label else self.email
