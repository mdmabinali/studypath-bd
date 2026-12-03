from django import forms

from .models import StudentProfile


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
