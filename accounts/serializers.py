from rest_framework import serializers
from rest_framework.validators import UniqueValidator
from django.contrib.auth import authenticate
from django.contrib.auth.password_validation import validate_password
from django.utils import timezone
from datetime import timedelta
from .models import User, Institute, UserPermission, InstituteSettings, InstituteInvitation, DeviceSession, ActivityLog
from .utils import generate_user_code, generate_password, send_credentials_email
from .subdomains import normalize_subdomain, validate_subdomain, subdomain_is_taken, is_platform_user
from .access import can_change_role, can_access_institute


class UniqueSubdomainValidator:
    """Case-insensitive uniqueness, excluding the institute being edited."""
    requires_context = True

    def __call__(self, value, serializer_field):
        instance = getattr(serializer_field.parent, 'instance', None)
        if subdomain_is_taken(value, exclude_pk=getattr(instance, 'pk', None)):
            raise serializers.ValidationError('This subdomain is already taken.', code='unique')


class SubdomainField(serializers.CharField):
    """
    Optional institute subdomain. Input is trimmed and lowercased; blank or
    null clears it (stored as NULL, so many institutes can have none).
    """

    def __init__(self, **kwargs):
        kwargs.setdefault('required', False)
        kwargs.setdefault('allow_null', True)
        kwargs.setdefault('allow_blank', True)
        kwargs.setdefault('validators', [validate_subdomain, UniqueSubdomainValidator()])
        super().__init__(**kwargs)

    def run_validation(self, data=serializers.empty):
        if isinstance(data, str):
            data = normalize_subdomain(data)
        return super().run_validation(data)


class InstituteSerializer(serializers.ModelSerializer):
    user_count = serializers.SerializerMethodField()
    active_user_count = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()
    
    class Meta:
        model = Institute
        fields = [
            'id', 'name', 'subdomain', 'domain', 'description', 'address', 'contact_email', 
            'contact_phone', 'website', 'logo', 'is_active', 'is_verified',
            'created_by', 'created_by_name', 'user_count', 'active_user_count',
            'created_at', 'updated_at'
        ]
        # Subdomains are assigned by the platform owner (platform_serializers),
        # not by institute admins, so a tenant cannot claim or change one here.
        # is_active and is_verified can only be modified explicitly by the platform owner.
        read_only_fields = [
            'id', 'subdomain', 'is_active', 'is_verified', 'created_at', 'updated_at',
            'user_count', 'active_user_count', 'created_by_name'
        ]

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # Ensure updating institute details never accidentally alters active or verified status
        attrs.pop('is_active', None)
        attrs.pop('is_verified', None)
        return attrs
    
    def get_user_count(self, obj):
        return obj.get_user_count()
    
    def get_active_user_count(self, obj):
        return obj.get_active_user_count()
    
    def get_created_by_name(self, obj):
        return obj.created_by.get_full_name() if obj.created_by else None




class InstituteCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating new institutes"""
    class Meta:
        model = Institute
        fields = [
            'name', 'domain', 'description', 'address', 'contact_email',
            'contact_phone', 'website', 'logo'
        ]
    
    def validate_domain(self, value):
        """Validate that domain is unique if provided"""
        if value and Institute.objects.filter(domain=value).exists():
            raise serializers.ValidationError("An institute with this domain already exists.")
        return value.lower() if value else None
    
    def create(self, validated_data):
        """Create institute and set the creator as super_admin"""
        user = self.context['request'].user
        validated_data['created_by'] = user
        validated_data['is_verified'] = True  # Auto-verify user-created institutes
        institute = Institute.objects.create(**validated_data)
        
        # Update user's institute and role - make them super_admin only for onboarding users
        if not is_platform_user(user):
            user.institute = institute
            user.role = 'super_admin'
            user.is_staff = True  # Give staff access
            user.save()
        
        # Auto-create 2 default exam patterns for this new institute
        try:
            from patterns.default_patterns import create_default_patterns_for_institute
            create_default_patterns_for_institute(institute, user)
        except Exception:
            pass  # Don't block registration if pattern creation fails
        
        return institute


class InstituteInvitationSerializer(serializers.ModelSerializer):
    institute_name = serializers.CharField(source='institute.name', read_only=True)
    invited_by_name = serializers.CharField(source='invited_by.get_full_name', read_only=True)
    is_expired = serializers.SerializerMethodField()
    
    class Meta:
        model = InstituteInvitation
        fields = [
            'id', 'institute', 'institute_name', 'email', 'role', 'invited_by',
            'invited_by_name', 'status', 'message', 'expires_at', 'is_expired',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'invited_by', 'status', 'created_at', 'updated_at']
        extra_kwargs = {
            'expires_at': {'required': False, 'allow_null': True}
        }
    
    def get_is_expired(self, obj):
        return obj.is_expired()
    
    def create(self, validated_data):
        """Create invitation with default 7-day expiration"""
        validated_data['invited_by'] = self.context['request'].user
        if not validated_data.get('expires_at'):
            validated_data['expires_at'] = timezone.now() + timedelta(days=7)
        return super().create(validated_data)


class UserRegistrationSerializer(serializers.ModelSerializer):
    username = serializers.CharField(
        required=False, allow_blank=True, max_length=150,
        validators=[UniqueValidator(queryset=User.objects.all(), message='A user with that username already exists.')],
    )
    password = serializers.CharField(write_only=True, validators=[validate_password])
    password_confirm = serializers.CharField(write_only=True)
    institute_id = serializers.IntegerField(required=False, allow_null=True)
    center_id = serializers.UUIDField(required=False, allow_null=True)
    role = serializers.CharField(required=False, allow_null=True, allow_blank=True)

    class Meta:
        model = User
        fields = [
            'email', 'username', 'first_name', 'last_name', 'password',
            'password_confirm', 'phone', 'institute_id', 'center_id', 'role'
        ]

    def validate_role(self, value):
        # Frontend sends some roles uppercase (e.g. 'SUPER_ADMIN')
        role = (value or 'student').lower()
        if role not in dict(User.ROLE_CHOICES):
            raise serializers.ValidationError(f"Unknown role '{value}'.")
        return role

    def validate_institute_id(self, value):
        if value and not Institute.objects.filter(id=value).exists():
            raise serializers.ValidationError(f"Institute with ID {value} does not exist.")
        return value

    def validate(self, attrs):
        if attrs.get('password') != attrs.get('password_confirm'):
            raise serializers.ValidationError({"password_confirm": "Passwords don't match."})

        # Centers live in the tenant DB the middleware selected for this request
        center_id = attrs.pop('center_id', None)
        if center_id:
            from accounts.models import Center
            center = Center.objects.filter(id=center_id).first()
            if center is None:
                raise serializers.ValidationError({"center_id": f"Center with ID {center_id} does not exist."})
            institute_id = attrs.get('institute_id')
            if institute_id and center.institute_id != institute_id:
                raise serializers.ValidationError({"center_id": "Center does not belong to this institute."})
            attrs['center'] = center

        # Auto-generate username from email if not provided
        if not attrs.get('username'):
            email = attrs.get('email', '')
            base_username = email.split('@')[0] if email else 'user'
            username = base_username
            counter = 1
            while User.objects.filter(username=username).exists():
                username = f"{base_username}_{counter}"
                counter += 1
            attrs['username'] = username

        return attrs

    def create(self, validated_data):
        validated_data.pop('password_confirm')
        institute_id = validated_data.pop('institute_id', None)
        center = validated_data.pop('center', None)
        role = validated_data.pop('role', None) or 'student'

        # center_id, not center=: the center row is in the tenant DB, the user in the shared one
        user = User.objects.create_user(
            **validated_data,
            institute_id=institute_id,
            center_id=center.id if center else None,
            role=role
        )

        # Record usage if it's a student (best-effort, never blocks registration)
        if user.role == 'student' and user.institute:
            from billing.utils import record_usage
            record_usage(user.institute, 'student_onboarding', reference_id=user.id)

        return user


class UserCreationSerializer(serializers.ModelSerializer):
    """
    Serializer for Admins creating users.
    Password is optional (auto-generated only when both password fields are empty/omitted).
    """
    username = serializers.CharField(
        required=False, allow_blank=True, max_length=150,
        validators=[UniqueValidator(queryset=User.objects.all(), message='A user with that username already exists.')],
    )
    password = serializers.CharField(write_only=True, required=False, allow_blank=True, trim_whitespace=False)
    password_confirm = serializers.CharField(write_only=True, required=False, allow_blank=True, trim_whitespace=False)
    institute_id = serializers.IntegerField(required=False, allow_null=True)
    center_id = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    role = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    phone_number = serializers.CharField(write_only=True, required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = User
        fields = [
            'id', 'email', 'username', 'first_name', 'last_name', 'password',
            'password_confirm', 'phone', 'phone_number', 'institute_id', 'center_id', 'role'
        ]
        read_only_fields = ['id']

    def validate_role(self, value):
        role = (value or 'student').lower()
        if role not in dict(User.ROLE_CHOICES):
            raise serializers.ValidationError(f"Unknown role '{value}'.")
        return role

    def validate(self, attrs):
        from .utils import generate_secure_password, resolve_user_creation_password

        role = (attrs.get('role') or 'student').lower()
        password, password_generated = resolve_user_creation_password(
            self.initial_data,
            lambda: generate_secure_password(role),
        )
        attrs['_resolved_password'] = password
        attrs['_password_generated'] = password_generated

        # Auto-generate username from email if omitted/blank
        if not attrs.get('username'):
            email = attrs.get('email', '')
            base_username = email.split('@')[0] if email else 'user'
            username = base_username
            counter = 1
            while User.objects.filter(username=username).exists():
                username = f"{base_username}_{counter}"
                counter += 1
            attrs['username'] = username

        # Validate center_id if provided
        center_id = attrs.get('center_id') or None
        if center_id:
            from accounts.models import Center
            center = Center.objects.filter(id=center_id).first()
            if center is None:
                raise serializers.ValidationError({'center_id': f'Center with ID {center_id} does not exist.'})
            req = self.context.get('request')
            eff_inst = attrs.get('institute_id') or (getattr(req.user, 'institute_id', None) if req else None)
            if eff_inst and center.institute_id != int(eff_inst):
                raise serializers.ValidationError({'center_id': 'Center does not belong to this institute.'})
            attrs['center_id'] = str(center.id)
        else:
            attrs['center_id'] = None

        return attrs

    def create(self, validated_data):
        validated_data.pop('password_confirm', None)
        validated_data.pop('password', None)
        password = validated_data.pop('_resolved_password')
        password_generated = validated_data.pop('_password_generated')

        institute_id = validated_data.pop('institute_id', None)
        center_id = validated_data.pop('center_id', None)
        role = (validated_data.pop('role', None) or 'student').lower()
        phone = validated_data.get('phone') or validated_data.pop('phone_number', None) or ''

        user = User.objects.create_user(
            username=validated_data.get('username'),
            email=validated_data.get('email'),
            password=password,
            first_name=validated_data.get('first_name') or '',
            last_name=validated_data.get('last_name') or '',
            phone=phone,
            phone_number=phone,
            institute_id=institute_id,
            center_id=center_id,
            role=role,
        )

        if institute_id:
            from accounts.models import UserInstituteMembership
            UserInstituteMembership.objects.using('default').get_or_create(
                user=user,
                institute_id=institute_id,
                defaults={'role': role, 'center_id': center_id, 'is_active': True},
            )

        if role == 'admin' and center_id:
            from accounts.models import Center
            center_obj = Center.objects.filter(id=center_id).first()
            if center_obj is not None:
                center_obj.admins.add(user)

        if password_generated and user.email:
            send_credentials_email(user, password)

        user._password_generated = password_generated
        if password_generated:
            user._raw_password = password

        if user.role == 'student' and user.institute:
            from billing.utils import record_usage
            record_usage(user.institute, 'student_onboarding', reference_id=user.id)

        return user

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['user_id'] = instance.id
        pw_gen = getattr(instance, '_password_generated', False)
        ret['password_generated'] = pw_gen
        if pw_gen and hasattr(instance, '_raw_password'):
            ret['password'] = instance._raw_password
        return ret


class UserSerializer(serializers.ModelSerializer):
    institute = InstituteSerializer(read_only=True)
    institute_id = serializers.IntegerField(read_only=True)  # Add institute_id for frontend
    full_name = serializers.CharField(source='get_full_name', read_only=True)
    center_id = serializers.CharField(required=False, allow_null=True)
    center_name = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'email', 'username', 'first_name', 'last_name', 'full_name',
            'role', 'institute', 'institute_id', 'center_id', 'center_name', 
            'phone', 'profile_picture', 'is_verified', 'is_active', 'created_at',
            'teacher_subjects'
        ]
        read_only_fields = ['id', 'email', 'created_at', 'institute_id', 'center_name']
    
    def get_center_id(self, obj):
        """Get center ID - either from direct assignment or from admin_centers"""
        try:
            if obj.center_id:
                return str(obj.center_id)
            # Check if user is admin of any center
            admin_center = getattr(obj, 'admin_centers', None)
            if admin_center:
                first = admin_center.first()
                if first:
                    return str(first.id)
        except Exception:
            pass
        return None
    
    def get_center_name(self, obj):
        """Get center name - either from direct assignment or from admin_centers"""
        try:
            if obj.center_id and obj.center:
                return obj.center.name
            admin_center = getattr(obj, 'admin_centers', None)
            if admin_center:
                first = admin_center.first()
                if first:
                    return first.name
        except Exception:
            pass
        return None

    def to_representation(self, instance):
        """Ensure center_id and center_name are correctly populated in output"""
        ret = super().to_representation(instance)
        # Use our custom logic for center_id and center_name to handle fallbacks
        ret['center_id'] = self.get_center_id(instance)
        ret['center_name'] = self.get_center_name(instance)
        return ret

    def validate(self, attrs):
        # Role and account-status changes need a sufficiently senior actor:
        # without this, anyone could PATCH their own profile to super_admin.
        request = self.context.get('request')
        actor = getattr(request, 'user', None)
        target = self.instance
        if target is not None and actor is not None and actor.is_authenticated:
            new_role = attrs.get('role')
            if new_role is not None and new_role.lower() != (target.role or '').lower():
                if not can_change_role(actor, target, new_role):
                    raise serializers.ValidationError({'role': 'You cannot change this role.'})
            for flag in ('is_active', 'is_verified'):
                if flag in attrs and attrs[flag] != getattr(target, flag):
                    if actor.pk == target.pk and not is_platform_user(actor):
                        raise serializers.ValidationError({flag: 'You cannot change this on your own account.'})
            # A center decides which center an admin manages: it must belong to
            # the user's institute (and one the actor may manage).
            center_id = attrs.get('center_id')
            if center_id and str(center_id) != str(target.center_id or ''):
                from .models import Center
                center_institute = Center.objects.filter(pk=center_id).values_list('institute_id', flat=True).first()
                if (center_institute is None
                        or not can_access_institute(actor, center_institute, write=True)
                        or (target.institute_id and center_institute != target.institute_id)):
                    raise serializers.ValidationError({'center_id': 'This center is not part of the institute.'})
        return attrs

    def update(self, instance, validated_data):
        """Allow updating center_id directly"""
        # Capture center_id if it's in the data, even if it's None/empty
        if 'center_id' in validated_data:
            center_id = validated_data.pop('center_id')
            instance.center_id = center_id if center_id else None
        
        # Update other fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
            
        instance.save()
        return instance


class UserLoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField()

    def validate(self, attrs):
        email = attrs.get('email')
        password = attrs.get('password')

        if email and password:
            user = authenticate(username=email, password=password)
            if not user:
                raise serializers.ValidationError('Invalid credentials')
            if not user.is_active:
                raise serializers.ValidationError('User account is disabled')
            attrs['user'] = user
        else:
            raise serializers.ValidationError('Must include email and password')

        return attrs


class UserPermissionSerializer(serializers.ModelSerializer):
    user = UserSerializer(read_only=True)
    granted_by = UserSerializer(read_only=True)

    class Meta:
        model = UserPermission
        fields = ['id', 'user', 'permission_type', 'granted_by', 'granted_at', 'expires_at', 'is_active']


class InstituteSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = InstituteSettings
        fields = '__all__'
        read_only_fields = ['institute']


class ChangePasswordSerializer(serializers.Serializer):
    old_password = serializers.CharField()
    new_password = serializers.CharField(validators=[validate_password])
    new_password_confirm = serializers.CharField()

    def validate(self, attrs):
        if attrs['new_password'] != attrs['new_password_confirm']:
            raise serializers.ValidationError("New passwords don't match")
        return attrs

    def validate_old_password(self, value):
        user = self.context['request'].user
        if not user.check_password(value):
            raise serializers.ValidationError("Old password is incorrect")
        return value



class DeviceSessionSerializer(serializers.ModelSerializer):
    """
    Serializer for DeviceSession model.
    
    **Feature: exam-security-enhancements, Property 3: Device information completeness**
    **Validates: Requirements 1.3**
    """
    user_email = serializers.EmailField(source='user.email', read_only=True)
    login_timestamp = serializers.DateTimeField(source='created_at', read_only=True)
    
    class Meta:
        model = DeviceSession
        fields = [
            'id',
            'user',
            'user_email',
            'device_fingerprint',
            'device_type',
            'browser',
            'os',
            'screen_resolution',
            'timezone',
            'ip_address',
            'user_agent',
            'is_active',
            'last_activity',
            'login_timestamp',
            'created_at',
            'expires_at'
        ]
        read_only_fields = [
            'id',
            'user',
            'user_email',
            'is_active',
            'last_activity',
            'login_timestamp',
            'created_at',
            'expires_at'
        ]


class DeviceCheckRequestSerializer(serializers.Serializer):
    """Serializer for device check request"""
    user_agent = serializers.CharField()
    screen_resolution = serializers.CharField()
    timezone = serializers.CharField()
    device_type = serializers.CharField()
    browser = serializers.CharField()
    os = serializers.CharField()
    ip_address = serializers.IPAddressField(required=False)


class DeviceCheckResponseSerializer(serializers.Serializer):
    """
    Serializer for device check response.
    
    **Feature: exam-security-enhancements, Property 3: Device information completeness**
    **Validates: Requirements 1.3**
    """
    has_conflict = serializers.BooleanField()
    conflict_info = serializers.DictField(required=False, allow_null=True)
    device_fingerprint = serializers.CharField()
    
    def to_representation(self, instance):
        """
        Ensure conflict_info contains all required fields when present.
        
        **Feature: exam-security-enhancements, Property 3: Device information completeness**
        **Validates: Requirements 1.3**
        """
        data = super().to_representation(instance)
        
        # Validate that conflict_info has all required fields
        if data.get('has_conflict') and data.get('conflict_info'):
            conflict_info = data['conflict_info']
            required_fields = ['device_type', 'browser', 'login_timestamp', 'last_activity']
            
            for field in required_fields:
                if field not in conflict_info:
                    raise serializers.ValidationError(
                        f"Conflict info missing required field: {field}"
                    )
        
        return data


class LogoutDeviceRequestSerializer(serializers.Serializer):
    """Serializer for logout device request"""
    device_fingerprint = serializers.CharField()


class ActivityLogSerializer(serializers.ModelSerializer):
    user_name = serializers.CharField(source='user.get_full_name', read_only=True)
    user_email = serializers.EmailField(source='user.email', read_only=True)
    log_type_display = serializers.CharField(source='get_log_type_display', read_only=True)

    class Meta:
        model = ActivityLog
        fields = [
            'id', 'log_type', 'log_type_display', 'title', 'description', 
            'timestamp', 'user', 'user_name', 'user_email', 'status', 
            'metadata', 'ip_address'
        ]
