from django import forms
from django.core.exceptions import ValidationError

from .models import ContactSubmission, JobApplication, JobPosting, NewsletterSubscriber, OfferSignup, QuoteRequest

MAX_RESUME_BYTES = 5 * 1024 * 1024


class ContactForm(forms.ModelForm):
    """Form for the contact page, matches the template field names."""

    class Meta:
        model = ContactSubmission
        fields = ['name', 'email', 'company', 'budget', 'project_type', 'message', 'timeline']
        widgets = {
            'name': forms.TextInput(attrs={'placeholder': 'John Smith', 'class': 'form-control', 'id': 'name'}),
            'email': forms.EmailInput(attrs={'placeholder': 'john@company.com', 'class': 'form-control', 'id': 'email'}),
            'company': forms.TextInput(attrs={'placeholder': 'Your Company', 'class': 'form-control', 'id': 'company'}),
            'budget': forms.Select(attrs={'class': 'form-control', 'id': 'budget'}),
            'project_type': forms.Select(attrs={'class': 'form-control', 'id': 'projectType'}),
            'message': forms.Textarea(attrs={'placeholder': "Tell us about your project...", 'class': 'form-control', 'id': 'message', 'rows': 5}),
            'timeline': forms.Select(attrs={'class': 'form-control', 'id': 'timeline'}),
        }

    # The values the contact page offers. Anything else came from a bot posting directly.
    BUDGETS = [('', 'Select a range...'), ('20k-50k', '₹20,000 to ₹50,000'), ('50k-1l', '₹50,000 to ₹1,00,000'),
               ('1l-2l', '₹1,00,000 to ₹2,00,000'), ('2l+', '₹2,00,000+')]
    PROJECTS = [('', 'How can we partner with you?'), ('online-store', 'Online Store'),
                ('online-store-marketing', 'Online Store + Marketing'), ('complete-growth', 'Complete Growth Package'),
                ('marketing', 'Digital Marketing & All-India Ads'), ('partner', 'Long-term Digital Partnership'),
                ('other', 'Not sure yet / Discuss on call')]
    TIMELINES = [('', 'When do you want to launch?'), ('asap', 'As soon as possible'), ('1-3months', '1-3 months'),
                 ('3-6months', '3-6 months'), ('6months+', '6+ months / flexible')]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['budget'] = forms.ChoiceField(choices=self.BUDGETS, required=False)
        self.fields['project_type'] = forms.ChoiceField(
            choices=self.PROJECTS, error_messages={'required': 'Choose how we can help.',
                                                   'invalid_choice': 'Choose how we can help.'})
        self.fields['timeline'] = forms.ChoiceField(choices=self.TIMELINES, required=False)
        self.fields['company'].required = False


class JobApplicationForm(forms.ModelForm):
    """Careers page: apply with resume (multipart)."""

    class Meta:
        model = JobApplication
        fields = ['job', 'full_name', 'email', 'phone', 'linkedin_url', 'cover_message', 'resume']
        widgets = {
            'job': forms.Select(attrs={'class': 'form-control', 'id': 'careerJob'}),
            'full_name': forms.TextInput(attrs={'class': 'form-control', 'id': 'careerName', 'placeholder': 'Your full name'}),
            'email': forms.EmailInput(attrs={'class': 'form-control', 'id': 'careerEmail', 'placeholder': 'you@email.com'}),
            'phone': forms.TextInput(attrs={'class': 'form-control', 'id': 'careerPhone', 'placeholder': '+91 …'}),
            'linkedin_url': forms.URLInput(attrs={'class': 'form-control', 'id': 'careerLinkedin', 'placeholder': 'https://linkedin.com/in/…'}),
            'cover_message': forms.Textarea(attrs={'class': 'form-control', 'id': 'careerCover', 'rows': 4, 'placeholder': 'Why BThinkX? What draws you to this role?'}),
            'resume': forms.ClearableFileInput(attrs={'class': 'form-control career-file-input', 'id': 'careerResume', 'accept': '.pdf,.doc,.docx,application/pdf,application/msword,application/vnd.openxmlformats-officedocument.wordprocessingml.document'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['job'].queryset = JobPosting.objects.filter(is_published=True).order_by(
            'sort_order', '-created_at'
        )
        self.fields['job'].required = False
        self.fields['job'].empty_label = 'General application (no specific role)'
        self.fields['linkedin_url'].required = False
        self.fields['cover_message'].required = False

    def clean_full_name(self):
        name = ' '.join(self.cleaned_data['full_name'].split())
        if len(name) < 2:
            raise ValidationError('Please enter your full name.')
        return name

    def clean_phone(self):
        phone = ' '.join(self.cleaned_data['phone'].split())
        if sum(ch.isdigit() for ch in phone) < 8:
            raise ValidationError('Enter a valid phone number.')
        return phone

    def clean_email(self):
        return self.cleaned_data['email'].strip().lower()

    def clean_resume(self):
        f = self.cleaned_data['resume']
        if f.size > MAX_RESUME_BYTES:
            raise ValidationError('Resume must be 5MB or smaller.')
        return f


class QuoteRequestForm(forms.ModelForm):
    """Lead-capture gate before a pricing-package PDF quotation download."""

    class Meta:
        model = QuoteRequest
        fields = ['name', 'phone', 'business_name', 'business_type', 'package']
        widgets = {
            'name': forms.TextInput(attrs={'placeholder': 'Your name', 'id': 'btxQuoteName'}),
            'phone': forms.TextInput(attrs={'placeholder': 'Phone / WhatsApp', 'id': 'btxQuotePhone'}),
            'business_name': forms.TextInput(attrs={'placeholder': 'Business / brand name', 'id': 'btxQuoteBusiness'}),
            'business_type': forms.Select(attrs={'id': 'btxQuoteBusinessType'}),
            'package': forms.HiddenInput(attrs={'id': 'btxQuotePackage'}),
        }


class NewsletterSubscribeForm(forms.ModelForm):
    class Meta:
        model = NewsletterSubscriber
        fields = ['email']
        widgets = {
            'email': forms.EmailInput(
                attrs={
                    'placeholder': 'your@email.com',
                    'autocomplete': 'email',
                    'class': 'newsletter-email-input',
                }
            ),
        }

    def clean_email(self):
        email = self.cleaned_data['email'].strip().lower()
        return email

    def save(self, commit=True):
        email = self.cleaned_data['email']
        sub, created = NewsletterSubscriber.objects.get_or_create(
            email=email,
            defaults={'is_active': True, 'source': 'blog'},
        )
        if not created and not sub.is_active:
            sub.is_active = True
            sub.source = 'blog'
            if commit:
                sub.save(update_fields=['is_active', 'source'])
        return sub


class OfferSignupForm(forms.ModelForm):
    """Name/phone/place/business name/plan — the Navaratri-style offer forms.
    `amount` is deliberately not a form field: the view maps `plan` to a
    price server-side so a tampered client-submitted amount is never trusted."""

    class Meta:
        model = OfferSignup
        fields = ['name', 'phone', 'place', 'business_name', 'plan']
        widgets = {
            'name': forms.TextInput(attrs={'placeholder': 'Your name', 'autocomplete': 'name'}),
            'phone': forms.TextInput(attrs={'placeholder': '9876543210', 'autocomplete': 'tel', 'inputmode': 'tel'}),
            'place': forms.TextInput(attrs={'placeholder': 'City / town', 'autocomplete': 'address-level2'}),
            'business_name': forms.TextInput(attrs={'placeholder': 'Your business name'}),
            'plan': forms.RadioSelect,
        }

    def clean_phone(self):
        phone = ''.join(ch for ch in self.cleaned_data['phone'] if ch.isdigit())
        if len(phone) < 10:
            raise ValidationError('Enter a valid phone number.')
        return phone
