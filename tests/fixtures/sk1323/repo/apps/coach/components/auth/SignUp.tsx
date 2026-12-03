import React, { useRef } from "react";
import { useForm } from "react-hook-form";
import { Button } from "@/components/ui/button";
import { Text } from "@/components/ui/text";
import { useSupabase } from "@/context/supabase-provider";
import { KeyboardAccessoryView } from "@/components/ui/keyboard-accessory-view";
import { useKeyboardFieldNavigation } from "@/hooks/useKeyboardFieldNavigation";

interface SignUpProps {
	onClose: () => void;
	onSwitchToSignIn?: () => void;
}

export default function SignUp({ onClose, onSwitchToSignIn }: SignUpProps) {
	const { signUp, upsertUserInfo } = useSupabase();
	const firstNameRef = useRef(null);
	const lastNameRef = useRef(null);
	const emailRef = useRef(null);
	const passwordRef = useRef(null);
	const { accessoryProps, inputProps } = useKeyboardFieldNavigation({
		firstName: () => firstNameRef.current?.focus(),
		lastName: () => lastNameRef.current?.focus(),
		email: () => emailRef.current?.focus(),
		password: () => passwordRef.current?.focus(),
	});
	const form = useForm({ defaultValues: { firstName: "", lastName: "", email: "", password: "" } });

	async function onSubmit(data) {
		await signUp(data.email, data.password);
		// First and last name are required fields of this form and are always saved.
		await upsertUserInfo({
			first_name: data.firstName,
			last_name: data.lastName,
		});
	}

	return (
		<>
			{/* First Name, Last Name, Email and Password inputs, each with inputProps(...) */}
			<KeyboardAccessoryView {...accessoryProps} />
			<Button onPress={() => form.handleSubmit(onSubmit)()}>
				<Text>Create Account</Text>
			</Button>
			<Button variant="link" onPress={onSwitchToSignIn || onClose}>
				<Text>Already have an account? Login</Text>
			</Button>
		</>
	);
}
