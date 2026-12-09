from django import forms

from .models import RequirementTemplate, StudentProfile, University


class StudentProfileForm(forms.ModelForm):
    """Form for creating and updating a visitor's StudentProfile."""

    class Meta:
        model = StudentProfile
        fields = [
            'first_name',
            'last_name',
            'mobile',
            'email',
            'ssc_gpa',
            'ssc_passing_year',
            'hsc_gpa',
            'hsc_passing_year',
            'bachelor_cgpa',
            'bachelor_passing_year',
            'ielts_overall',
        ]
        widgets = {
            'first_name': forms.TextInput(attrs={
                'id': 'firstName',
                'placeholder': 'First Name',
                'autocomplete': 'given-name',
                'required': True,
            }),
            'last_name': forms.TextInput(attrs={
                'id': 'lastName',
                'placeholder': 'Last Name',
                'autocomplete': 'family-name',
                'required': True,
            }),
            'mobile': forms.TextInput(attrs={
                'id': 'mobile',
                'type': 'tel',
                'placeholder': 'e.g. +8801XXXXXXXXX',
                'pattern': r'[0-9+\(\)\- ]{8,20}',
                'autocomplete': 'tel',
                'required': True,
            }),
            'email': forms.EmailInput(attrs={
                'id': 'email',
                'placeholder': 'you@example.com',
                'autocomplete': 'email',
                'required': True,
            }),
            'ssc_gpa': forms.NumberInput(attrs={
                'id': 'ssc',
                'min': '0',
                'max': '5',
                'step': '0.01',
                'placeholder': 'e.g. 4.75',
                'required': True,
            }),
            'ssc_passing_year': forms.NumberInput(attrs={
                'id': 'sscYear',
                'min': '1980',
                'max': '2035',
                'placeholder': 'e.g. 2020',
                'required': True,
            }),
            'hsc_gpa': forms.NumberInput(attrs={
                'id': 'hsc',
                'min': '0',
                'max': '5',
                'step': '0.01',
                'placeholder': 'e.g. 4.50',
                'required': True,
            }),
            'hsc_passing_year': forms.NumberInput(attrs={
                'id': 'hscYear',
                'min': '1980',
                'max': '2035',
                'placeholder': 'e.g. 2022',
                'required': True,
            }),
            'bachelor_cgpa': forms.NumberInput(attrs={
                'id': 'bachelor',
                'min': '0',
                'max': '4',
                'step': '0.01',
                'placeholder': 'e.g. 3.20',
            }),
            'bachelor_passing_year': forms.NumberInput(attrs={
                'id': 'bachelorYear',
                'min': '1980',
                'max': '2035',
                'placeholder': 'e.g. 2025',
            }),
            'ielts_overall': forms.NumberInput(attrs={
                'id': 'ielts',
                'min': '0',
                'max': '9',
                'step': '0.5',
                'placeholder': 'e.g. 6.5',
                'required': True,
            }),
        }

    def clean_first_name(self):
        value = self.cleaned_data['first_name'].strip()
        if not value:
            raise forms.ValidationError('Please enter your first name.')
        return value

    def clean_last_name(self):
        value = self.cleaned_data['last_name'].strip()
        if not value:
            raise forms.ValidationError('Please enter your last name.')
        return value

    def clean_mobile(self):
        return self.cleaned_data['mobile'].strip()

    def clean_email(self):
        return self.cleaned_data['email'].strip().lower()


class CourseCSVImportForm(forms.Form):
    """Admin form for uploading a CSV of courses belonging to one selected University."""

    IMPORT_CREATE_ONLY = 'create_only'
    IMPORT_UPDATE_EXISTING = 'update_existing'
    IMPORT_MODE_CHOICES = [
        (
            IMPORT_CREATE_ONLY,
            'Add new courses only (reject duplicates — safest default)',
        ),
        (
            IMPORT_UPDATE_EXISTING,
            'Explicit Update Mode (create new courses & update matching existing courses; blank cells are preserved)',
        ),
    ]

    university = forms.ModelChoiceField(
        queryset=University.objects.select_related('country').order_by('country__name', 'name'),
        empty_label='— Select a university —',
        help_text='All courses in this CSV will be linked to this university.',
    )
    csv_file = forms.FileField(
        label='CSV file',
        help_text='Upload a .csv file (max 2 MB). Download the CSV template above first.',
    )
    import_mode = forms.ChoiceField(
        choices=IMPORT_MODE_CHOICES,
        initial=IMPORT_CREATE_ONLY,
        widget=forms.RadioSelect,
    )
    requirement_template = forms.ModelChoiceField(
        queryset=RequirementTemplate.objects.order_by('degree_level', 'name'),
        required=False,
        empty_label='None — use only values from the CSV file',
        help_text='Optional: fill blank requirement cells from a verified template (only if all rows share those requirements).',
    )


class ApplyRequirementTemplateForm(forms.Form):
    """Admin bulk-action form to apply a reusable requirement template explicitly."""

    requirement_template = forms.ModelChoiceField(
        queryset=RequirementTemplate.objects.order_by('degree_level', 'name'),
        empty_label='— Select a verified requirement template —',
    )
    overwrite_existing = forms.BooleanField(
        required=False,
        initial=False,
        label='Overwrite existing non-blank requirements on matching courses',
        help_text='Leave unchecked to fill ONLY blank fields and never overwrite existing verified values.',
    )
    confirm_genuinely_shared = forms.BooleanField(
        required=True,
        label='I confirm these selected courses genuinely share this template’s verified admission requirements.',
    )

