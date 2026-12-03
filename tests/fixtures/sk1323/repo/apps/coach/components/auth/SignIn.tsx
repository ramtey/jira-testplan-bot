import React, { useRef } from "react";
import { useForm } from "react-hook-form";
import { TouchableOpacity } from "@gorhom/bottom-sheet";
import { Button } from "@/components/ui/button";
import { Text } from "@/components/ui/text";
import { useSupabase } from "@/context/supabase-provider";
import AppleAuth from "@/components/auth/AppleAuth";
import { KeyboardAccessoryView } from "@/components/ui/keyboard-accessory-view";
import { useKeyboardFieldNavigation } from "@/hooks/useKeyboardFieldNavigation";

interface SignInProps {
	onClose: () => void;
	onSwitchToSignUp?: () => void;
	onSwitchToForgotPassword?: () => void;
}

export default function SignIn({
	onClose,
	onSwitchToForgotPassword,
}: SignInProps) {
	const { signInWithPassword } = useSupabase();
	const emailRef = useRef(null);
	const passwordRef = useRef(null);
	const { accessoryProps, inputProps } = useKeyboardFieldNavigation({
		email: () => emailRef.current?.focus(),
		password: () => passwordRef.current?.focus(),
	});
	const form = useForm({ defaultValues: { email: "", password: "" } });

	async function onSubmit(data) {
		await signInWithPassword(data.email, data.password);
		onClose();
	}

	return (
		<>
			{/* Email and Password inputs, each with inputProps(...) */}
			<KeyboardAccessoryView {...accessoryProps} />
			<Button onPress={() => form.handleSubmit(onSubmit)()}>
				<Text>Sign In</Text>
			</Button>
			<AppleAuth />
			<TouchableOpacity onPress={onSwitchToForgotPassword}>
				<Text>Forgot Password?</Text>
			</TouchableOpacity>
		</>
	);
}
